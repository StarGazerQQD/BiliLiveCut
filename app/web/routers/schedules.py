"""录制预约."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from app.web.contracts import ScheduleItem, StatusResponse
from app.web.services import schedules as schedules_service


class ScheduleRequest(BaseModel):
    """录制预约请求体。"""

    model_config = ConfigDict(extra="forbid")

    room_id: int
    scheduled_at: str
    recurrent: str = ""


router = APIRouter()


@router.get("/schedules", response_model=list[ScheduleItem])
def get_schedules() -> list[dict[str, Any]]:
    """返回所有录制预约。"""
    return schedules_service.list_schedules()


@router.post("/schedules", response_model=ScheduleItem)
def create_schedule(req: ScheduleRequest) -> dict[str, Any]:
    """创建一个录制预约。"""
    try:
        return schedules_service.create_schedule(req.room_id, req.scheduled_at, req.recurrent)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/schedules/{schedule_id}", response_model=StatusResponse)
def delete_schedule(schedule_id: int) -> dict[str, str]:
    """删除一个录制预约。"""
    try:
        schedules_service.delete_schedule(schedule_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "deleted"}


@router.patch("/schedules/{schedule_id}", response_model=ScheduleItem)
def patch_schedule(schedule_id: int, enabled: bool) -> dict[str, Any]:
    """启用/禁用录制预约。"""
    try:
        return schedules_service.toggle_schedule(schedule_id, enabled)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
