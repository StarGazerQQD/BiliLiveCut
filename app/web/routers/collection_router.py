"""P2 合集编辑器路由。"""

from __future__ import annotations

from functools import partial

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.core.execution import run_sync
from app.web.contracts import (
    CollectionDetailResponse,
    JobAcceptedResponse,
    StatusResponse,
)

collection_router = APIRouter(prefix="/collection", tags=["collection"])


class ReorderEventsRequest(BaseModel):
    """重排事件请求。"""

    model_config = ConfigDict(extra="forbid")

    event_ids: list[int] = Field(max_length=256)
    chapter_titles: dict[str, str] | None = Field(default=None, max_length=256)


class RenderCollectionRequest(BaseModel):
    """渲染合集请求。"""

    model_config = ConfigDict(extra="forbid")

    event_ids: list[int] = Field(max_length=256)
    chapter_titles: list[str] | None = Field(default=None, max_length=256)
    include_chapter_cards: bool = True


@collection_router.get("/api/{topic_id}", response_model=CollectionDetailResponse, response_model_exclude_unset=True)
def get_collection_data(topic_id: int) -> dict:
    """获取合集编辑所需数据:主题+事件列表+重叠检测。"""
    from app.analysis.topic_cluster import get_topic as _gt
    from app.pipeline.collection import detect_overlap, get_collection_events
    from app.web.services.source_identity import attach_session_sources

    topic = _gt(topic_id)
    if topic is None:
        raise HTTPException(status_code=404, detail="主题不存在")
    attach_session_sources([topic])
    events = get_collection_events(topic_id)
    overlaps = detect_overlap(events)
    return {
        "topic": topic,
        "events": events,
        "overlaps": overlaps,
        "total_duration_s": sum(e.get("duration_s", 0) for e in events),
    }


@collection_router.post("/api/{topic_id}/reorder", response_model=StatusResponse)
def reorder_events(topic_id: int, req: ReorderEventsRequest) -> dict:
    """保存事件顺序及章节标题。"""
    from app.analysis.topic_cluster import reorder_topic_events

    ok = reorder_topic_events(topic_id, req.event_ids, req.chapter_titles)
    if not ok:
        raise HTTPException(status_code=400, detail="排序保存失败")
    return {"status": "reordered"}


@collection_router.post("/api/{topic_id}/render", response_model=JobAcceptedResponse)
async def render_collection(
    topic_id: int,
    request: Request,
    req: RenderCollectionRequest,
) -> dict:
    """把合集 MP4 渲染提交到后台作业。"""
    from app.analysis.topic_cluster import get_topic
    from app.web.services.background_jobs import web_job_manager
    from app.web.services.review_workflow import review_actor

    topic = await run_sync(partial(get_topic, topic_id))
    if topic is None:
        raise HTTPException(status_code=404, detail="主题不存在")
    actor, _ = review_actor(request)
    job = await web_job_manager.enqueue(
        "collection_render",
        {
            "topic_id": topic_id,
            "session_id": topic["session_id"],
            "event_ids": req.event_ids,
            "chapter_titles": req.chapter_titles,
            "include_chapter_cards": req.include_chapter_cards,
        },
        label=f"主题 #{topic_id} 合集渲染",
        owner=actor,
        dedup_key=f"collection-render:{topic_id}",
    )
    return {"status": "accepted", "job": job}


@collection_router.post("/api/{topic_id}/copywriter", response_model=JobAcceptedResponse)
async def generate_copywriter(topic_id: int, request: Request, req: RenderCollectionRequest | None = None) -> dict:
    """把主题合集文案生成（LLM 调用）提交至后台作业。"""
    from app.analysis.topic_cluster import get_topic
    from app.web.services.background_jobs import web_job_manager
    from app.web.services.review_workflow import review_actor

    topic = await run_sync(partial(get_topic, topic_id))
    if topic is None:
        raise HTTPException(status_code=404, detail="主题不存在")
    if req is None and topic["event_count"] > 256:
        raise HTTPException(422, "单次合集文案最多包含 256 个事件，请先拆分主题")
    actor, _ = review_actor(request)
    job = await web_job_manager.enqueue(
        "collection_copywriter",
        {"topic_id": topic_id, **(req.model_dump() if req is not None else {})},
        label=f"主题 #{topic_id} 合集文案生成",
        owner=actor,
        dedup_key=f"collection-copywriter:{topic_id}",
    )
    return {"status": "accepted", "job": job}
