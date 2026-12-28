"""设置上传."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from app.publishing import scheduler as publish_scheduler
from app.recording.library_rebuild import LibraryRebuild
from app.web.services import clips as clips_service
from app.web.services import notifications as notifications_service
from app.web.services import publishing as publishing_service
from app.web.services import settings as settings_service

_MAX_QUERY_LIMIT = 500
_MAX_QUERY_DAYS = 365


def _clamp(v, lo, hi):
    return max(lo, min(v, hi))


class WebPortRequest(BaseModel):
    """下次启动时生效的 Web 端口。"""

    model_config = ConfigDict(extra="forbid")

    web_port: int


class MissingSubmissionConfirmation(BaseModel):
    """确认已人工核实指定成片和投稿次数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    clip_id: int = Field(gt=0)
    publish_generation: int = Field(ge=0)
    confirmed: StrictBool

    @field_validator("confirmed")
    @classmethod
    def check_confirmation(cls, value: bool) -> bool:
        """拒绝未勾选的确认请求。"""
        if not value:
            raise ValueError("必须先核实平台未收稿")
        return value


router = APIRouter()


from app.core.configuration import (  # noqa: E402
    ConfigurationChange,
    ConfigurationConflict,
    configuration_view,
    save_configuration,
)
from app.core.resource_governor import PerformanceGovernorView, governor_status_view  # noqa: E402
from app.web.contracts import (  # noqa: E402
    ClipsDirResponse,
    ClipSubmissionResponse,
    ConfigurationViewResponse,
    JobAcceptedResponse,
    JobOnlyResponse,
    NotificationItem,
    SettingsOverviewResponse,
    StatusResponse,
    UploadTaskItem,
)


@router.get("/settings/performance", response_model=PerformanceGovernorView)
def get_performance_governor_status() -> PerformanceGovernorView:
    """返回实时生效的主机性能档位、线程配额、硬件编码并发与 GPU 占空比预算。"""
    return governor_status_view()


@router.get("/settings/configuration", response_model=ConfigurationViewResponse)
def get_configuration() -> dict[str, Any]:
    """返回完整业务配置注册表及脱敏后的有效值。"""
    return configuration_view()


@router.patch("/settings/configuration", response_model=ConfigurationViewResponse)
def patch_configuration(req: ConfigurationChange) -> dict[str, Any]:
    """原子保存业务配置；过期表单返回冲突而不覆盖新设置。"""
    try:
        return save_configuration(req)
    except ConfigurationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/settings", response_model=SettingsOverviewResponse)
def get_settings() -> dict[str, Any]:
    """返回可切换的运行时开关与上传配置概览。"""
    return settings_service.get_settings_view()


@router.post("/settings/storage-rebuild", status_code=202, response_model=JobOnlyResponse)
async def create_storage_rebuild(req: LibraryRebuild, request: Request) -> dict[str, Any]:
    """管理员指定停写副本，通过后台作业生成独立的新库。"""
    from app.web.services.background_jobs import web_job_manager
    from app.web.services.review_workflow import review_actor

    actor, role = review_actor(request)
    if role != "admin":
        raise HTTPException(status_code=403, detail="只有管理员可以重建媒体库")
    await web_job_manager.start()
    job = await web_job_manager.enqueue(
        "storage_rebuild", req.model_dump(mode="json"), label="重建历史媒体库", owner=actor
    )
    return {"job": job}


@router.patch("/settings/port", response_model=SettingsOverviewResponse)
def patch_web_port(req: WebPortRequest) -> dict[str, Any]:
    """更新下次启动的端口。"""
    try:
        return settings_service.update_web_port(req.web_port)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/uploads", response_model=list[UploadTaskItem])
def get_uploads(limit: int = 50) -> list[dict[str, Any]]:
    """返回上传任务队列。"""
    limit = _clamp(limit, 1, _MAX_QUERY_LIMIT)
    return publishing_service.list_uploads(limit=limit)


def _publish_admin(request: Request) -> str:
    from app.web.services.review_workflow import review_actor

    actor, role = review_actor(request)
    if role != "admin":
        raise HTTPException(403, "仅管理员可安排投稿")
    return actor


@router.get("/uploads/schedule")
def schedule_targets(request: Request) -> list[str]:
    """只列出当前可以预约的上传器。"""
    _publish_admin(request)
    return list(publish_scheduler.targets())


@router.post("/uploads/schedule")
def schedule_uploads(request: Request, payload: publish_scheduler.PublishPlan) -> list[int]:
    """逐片确认投稿时间和目标平台。"""
    actor = _publish_admin(request)
    try:
        return publish_scheduler.schedule(payload, actor)
    except (ValueError, OSError) as exc:
        raise HTTPException(
            409, str(exc) if isinstance(exc, publish_scheduler.ScheduleConflict) else "无法核对成片文件或授权"
        ) from exc


@router.post("/uploads/schedule/{task_id}/cancel")
def cancel_scheduled_upload(task_id: int, request: Request) -> dict[str, str]:
    """仅取消尚未领取的预约。"""
    _publish_admin(request)
    try:
        publish_scheduler.cancel(task_id)
    except publish_scheduler.ScheduleConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"status": "cancelled"}


@router.post("/clips/{clip_id}/enqueue", response_model=ClipSubmissionResponse, response_model_exclude_unset=True)
async def enqueue_upload(clip_id: int, request: Request) -> dict[str, Any]:
    """把成品上传提交到后台作业。"""
    from app.web.services.review_workflow import review_actor

    actor, _ = review_actor(request)
    try:
        return await clips_service.submit_clip_upload(clip_id, actor)
    except clips_service.ClipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/uploads/{task_id}/confirm-not-received", response_model=StatusResponse)
def confirm_not_received(task_id: int, req: MissingSubmissionConfirmation, request: Request) -> dict[str, str]:
    """人工确认平台未收稿，仅允许管理员操作。"""
    from app.web.services.review_workflow import review_actor

    actor, role = review_actor(request)
    if role != "admin":
        raise HTTPException(status_code=403, detail="只有管理员可以确认平台未收稿")
    try:
        publishing_service.confirm_not_received(task_id, req.clip_id, req.publish_generation, actor)
    except clips_service.ClipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "failed_permanent"}


@router.post("/uploads/{task_id}/retry", response_model=JobAcceptedResponse)
async def retry_upload(task_id: int, request: Request) -> dict[str, Any]:
    """把上传重试提交到后台作业。"""
    from app.web.services.review_workflow import review_actor

    actor, _ = review_actor(request)
    try:
        return await clips_service.submit_upload_retry(task_id, actor)
    except clips_service.ClipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="上传任务不存在") from exc


@router.get("/notifications", response_model=list[NotificationItem])
def get_notifications(since_id: int = 0) -> list[dict[str, Any]]:
    """返回比 since_id 更新的通知(供前端轮询弹出提示)。"""
    return notifications_service.get_notifications(since_id=since_id)


@router.post("/open-clips-dir", response_model=ClipsDirResponse)
def open_clips_dir(
    request: Request,
    session_id: int | None = Query(default=None, gt=0),
    unknown_session: bool = False,
) -> dict[str, str]:
    """返回成品目录，仅本机控制台可请求打开文件管理器。"""
    if session_id is not None and unknown_session:
        raise HTTPException(status_code=422, detail="场次筛选与未关联场次不能同时使用")
    try:
        path = clips_service.open_clips_directory(
            session_id=session_id,
            unknown_session=unknown_session,
            allow_desktop=getattr(request.state, "allow_desktop", False),
        )
        return {"clips_dir": path}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
