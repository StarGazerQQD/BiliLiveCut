# ruff: noqa: D100
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.analysis.editorial_review_sources import media_validation_scope
from app.analysis.knowledge import KnowledgeConflict
from app.analysis.model_outputs import ModelOutput, OutputKind, read_outputs
from app.analysis.reanalysis_targets import ReanalysisSelection, preview_reanalysis
from app.analysis.reanalysis_versions import EditionView, editions, restore, restore_windows
from app.db.entities import RecordingSession
from app.db.session import get_session
from app.web.editorial_contracts import EditorialJobAccepted, EditorialPreview, EditorialSubmission
from app.web.services.background_jobs import web_job_manager
from app.web.services.editorial_reanalysis import enqueue_editorial_reanalysis
from app.web.services.evaluation_lab import (
    LabComparison,
    LabReport,
    LabState,
    LabStep,
    StepResult,
    compare,
    lab_state,
    run_step,
)
from app.web.services.review_workflow import review_actor
from app.web.services.session_chapters import ChapterEdit, ChapterView, read_chapters, save_chapters

router = APIRouter()


@router.get("/sessions/{session_id}/model-outputs")
def session_model_outputs(
    session_id: int,
    kind: OutputKind | None = None,
    target_id: Annotated[int | None, Query(ge=1)] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> list[ModelOutput]:
    """返回本场次可查看的模型输出和校验问题记录。"""
    if target_id is not None and kind is None:
        raise HTTPException(422, "按对象读取时请指定类型")
    with get_session() as db:
        if db.get(RecordingSession, session_id) is None:
            raise HTTPException(404, "场次不存在")
        return read_outputs(db, session_id, kind, target_id, offset, limit)


def _admin(request: Request) -> str:
    actor, role = review_actor(request)
    if role != "admin":
        raise HTTPException(status_code=403, detail="此编辑操作需要管理员权限")
    return actor


def _session_selection(session_id: int, selection: ReanalysisSelection) -> None:
    if session_id != selection.session_id:
        raise HTTPException(status_code=422, detail="选择的场次与请求路径不一致")


@router.get("/sessions/{session_id}/evaluation-lab")
def evaluation_overview(session_id: int, request: Request) -> LabState:
    """列出本场冻结样本和已启用的分析路由。"""
    _admin(request)
    return lab_state(session_id)


@router.post("/sessions/{session_id}/evaluation-lab")
def freeze_evaluation(session_id: int, request: Request) -> LabState:
    """按审核事实冻结独立的调参基准集。"""
    _admin(request)
    try:
        return lab_state(session_id, freeze=True)
    except ValueError as exc:
        raise HTTPException(409, "录制区间、审核数据或历史判断无法核验") from exc


@router.post("/sessions/{session_id}/evaluation-lab/step")
def evaluate_sample(session_id: int, payload: LabStep, request: Request) -> StepResult:
    """按管理员确认的路由评测下一个样本，或单独重试指定样本。"""
    _admin(request)
    try:
        return run_step(session_id, payload)
    except ValueError as exc:
        raise HTTPException(409, "模型输入或历史判断无法核验") from exc


@router.post("/sessions/{session_id}/evaluation-lab/compare")
def compare_evaluations(session_id: int, payload: LabComparison, request: Request) -> LabReport:
    """在相同样本上比较两组决策，无外部调用。"""
    _admin(request)
    return compare(session_id, payload)


class RestoreEdition(BaseModel):
    """恢复明确选择的版本，并核对用户看到的当前版本。"""

    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    expected: int = Field(ge=1)
    side: Literal["before", "after"]


@router.get("/sessions/{session_id}/editorial-reanalysis/versions")
def editorial_versions(
    session_id: int, request: Request, offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100)
) -> list[EditionView]:
    """查看本场机器判断的前后差异。"""
    _admin(request)
    with get_session() as db:
        return editions(db, session_id, offset, limit)


from app.web.contracts import EditorialVersionRestoreResponse  # noqa: E402


@router.post(
    "/sessions/{session_id}/editorial-reanalysis/versions/{group}/restore",
    response_model=EditorialVersionRestoreResponse,
)
def restore_editorial_version(
    session_id: int, group: Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")], payload: RestoreEdition, request: Request
) -> dict[str, int]:
    """采用已保存的结果，并登记一次新的版本变更。"""
    actor = _admin(request)
    with (
        media_validation_scope(load_windows=lambda db: restore_windows(db, session_id, group)),
        get_session(operation="editorial_restore") as db,
    ):
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            saved = restore(db, session_id, group, payload.revision, payload.side, payload.expected, actor)
        except KeyError as exc:
            raise HTTPException(404, "重评版本不存在") from exc
        except KnowledgeConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"revision": saved.revision}


@router.get("/sessions/{session_id}/chapters")
def session_chapters(session_id: int) -> ChapterView:
    """读取章节、版本及原片定位。"""
    with get_session() as db:
        try:
            return read_chapters(db, session_id)
        except KeyError as exc:
            raise HTTPException(404, "场次不存在") from exc


@router.put("/sessions/{session_id}/chapters")
def edit_chapters(session_id: int, payload: ChapterEdit, request: Request) -> ChapterView:
    """保存用户实际核对过的章节和边界。"""
    actor = _admin(request)
    with get_session(operation="session_chapters") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            return save_chapters(db, session_id, payload, actor)
        except KeyError as exc:
            raise HTTPException(404, "场次不存在") from exc
        except KnowledgeConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.post("/sessions/{session_id}/editorial-reanalysis/preview", response_model=EditorialPreview)
def preview_editorial_reanalysis(
    session_id: int, selection: ReanalysisSelection, request: Request
) -> dict[str, object]:
    """只读预览，查询失败或刷新都不启动模型和作业。"""
    _admin(request)
    _session_selection(session_id, selection)
    try:
        with get_session() as db:
            return preview_reanalysis(db, selection)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/editorial-reanalysis", response_model=EditorialJobAccepted, status_code=202)
async def submit_editorial_reanalysis(
    session_id: int, payload: EditorialSubmission, request: Request
) -> EditorialJobAccepted:
    """以当前预览显式排队，可在已有作业接口查询、取消和恢复。"""
    actor = _admin(request)
    _session_selection(session_id, payload.selection)
    try:
        await web_job_manager.start()
        job = await enqueue_editorial_reanalysis(web_job_manager, payload.selection, payload.fingerprint, actor=actor)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return EditorialJobAccepted(job_id=job["id"], status=job["status"], status_url=f"/api/jobs/{job['id']}")
