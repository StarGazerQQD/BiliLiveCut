"""系统日志."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException

from app.web.contracts import SystemLogItem
from app.web.services import logs as logs_service

_MAX_QUERY_LIMIT = 500
_MAX_QUERY_DAYS = 365


def _clamp(v, lo, hi):
    return max(lo, min(v, hi))


router = APIRouter()


@router.get("/logs", response_model=list[SystemLogItem])
def get_logs(
    limit: int = 100,
    level: str | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """返回系统日志(WARNING 及以上)。"""
    limit = _clamp(limit, 1, _MAX_QUERY_LIMIT)
    try:
        return logs_service.list_logs(limit=limit, level=level, start_at=start_at, end_at=end_at)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
