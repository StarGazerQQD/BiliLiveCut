"""网感资料库."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from app.web.contracts import JobAcceptedResponse, TrendsOverviewResponse
from app.web.services import trends as trends_service

_MAX_QUERY_LIMIT = 500
_MAX_QUERY_DAYS = 365


def _clamp(v, lo, hi):
    return max(lo, min(v, hi))


class TrendCollectRequest(BaseModel):
    """网感资料收集请求体。"""

    model_config = ConfigDict(extra="forbid")

    topic: str = ""


router = APIRouter()


@router.get("/trends", response_model=TrendsOverviewResponse)
def get_trends(limit: int = 30, days: int = 7) -> dict[str, Any]:
    """返回网感资料库概览(近期热门条目 + 热词排行)。"""
    limit = _clamp(limit, 1, _MAX_QUERY_LIMIT)
    days = _clamp(days, 1, _MAX_QUERY_DAYS)
    return trends_service.trends_overview(limit=limit, days=days)


@router.post("/trends/collect", response_model=JobAcceptedResponse)
async def collect_trends(request: Request, req: TrendCollectRequest | None = None) -> dict[str, Any]:
    """把联网网感采集提交至后台作业，避免外部网络 I/O 阻塞 HTTP 线程池。"""
    from app.web.services.background_jobs import web_job_manager
    from app.web.services.review_workflow import review_actor

    topic = (req.topic if req else "").strip()
    actor, _ = review_actor(request)
    label = f"网感资料采集（{topic}）" if topic else "网感资料采集"
    try:
        job = await web_job_manager.enqueue(
            "trend_collect",
            {"topic": topic},
            label=label,
            owner=actor,
            dedup_key=f"trend-collect:topic:{topic}" if topic else "trend-collect:default",
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="无法登记网感采集，请核对当前作业") from exc
    return {"status": "accepted", "job": job}
