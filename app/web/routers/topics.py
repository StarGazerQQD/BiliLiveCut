"""主题管理."""

from __future__ import annotations

from functools import partial
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, field_validator

from app.core.execution import run_sync
from app.web.contracts import (
    JobAcceptedResponse,
    StatusResponse,
    TopicDetail,
    TopicListResponse,
    TopicSplitResponse,
)
from app.web.services.source_identity import attach_session_sources


class MergeTopicsRequest(BaseModel):
    """合并主题请求体（将 source_id 并入 target_id）。"""

    model_config = ConfigDict(extra="forbid")

    source_id: int
    target_id: int


class TopicUpdateRequest(BaseModel):
    """主题信息更新请求体。"""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    summary: str | None = None
    keywords_json: str | None = None
    status: str | None = None
    is_collection: bool | None = None


class SplitTopicRequest(BaseModel):
    """拆分主题请求体（提取指定事件组成新主题）。"""

    model_config = ConfigDict(extra="forbid")

    event_ids: list[int]

    @field_validator("event_ids")
    @classmethod
    def _non_empty_ids(cls, v):
        if not v:
            raise ValueError("event_ids empty")
        return v


class ReorderTopicRequest(BaseModel):
    """主题内视频重排序请求体。"""

    model_config = ConfigDict(extra="forbid")

    event_ids: list[int]


router = APIRouter()


@router.get("/topics", response_model=TopicListResponse)
def list_topics(session_id: int | None = None) -> dict[str, Any]:
    """获取主题列表。"""
    from app.analysis.topic_cluster import list_topics as _lt

    topics = _lt(session_id=session_id)
    attach_session_sources(topics)
    return {"topics": topics}


@router.get("/topics/{topic_id}", response_model=TopicDetail)
def get_topic(topic_id: int) -> dict[str, Any]:
    """获取单个主题详情。"""
    from app.analysis.topic_cluster import get_topic as _gt

    t = _gt(topic_id)
    if t is None:
        raise HTTPException(status_code=404, detail="主题不存在")
    attach_session_sources([t])
    return t


@router.patch("/topics/{topic_id}", response_model=StatusResponse)
def update_topic(topic_id: int, body: TopicUpdateRequest) -> dict[str, str]:
    """更新主题属性(title/summary/keywords/status/is_collection)。"""
    from app.analysis.topic_cluster import update_topic as _ut

    ok = _ut(topic_id, **body.model_dump(exclude_none=True))
    if not ok:
        raise HTTPException(status_code=404, detail="主题不存在")
    return {"status": "updated"}


@router.post("/topics/{topic_id}/events/{event_id}", response_model=StatusResponse)
def add_event_to_topic(topic_id: int, event_id: int) -> dict[str, str]:
    """将事件加入主题。"""
    from app.analysis.topic_cluster import add_event_to_topic as _ae

    if not _ae(event_id, topic_id):
        raise HTTPException(status_code=400, detail="事件或主题不存在，或不属于同一场次")
    return {"status": "added"}


@router.delete("/topics/{topic_id}/events/{event_id}", response_model=StatusResponse)
def remove_event_from_topic(topic_id: int, event_id: int) -> dict[str, str]:
    """从主题移除事件。"""
    from app.analysis.topic_cluster import remove_event_from_topic as _re

    ok = _re(event_id, topic_id)
    if not ok:
        raise HTTPException(status_code=404, detail="关联不存在")
    return {"status": "removed"}


@router.post("/topics/merge", response_model=StatusResponse)
def merge_topics(req: MergeTopicsRequest) -> dict[str, str]:
    """合并两个主题。"""
    from app.analysis.topic_cluster import merge_topics as _mt

    ok = _mt(req.source_id, req.target_id)
    if not ok:
        raise HTTPException(status_code=400, detail="合并失败")
    return {"status": "merged"}


@router.post("/topics/{topic_id}/split", response_model=TopicSplitResponse)
def split_topic(topic_id: int, req: SplitTopicRequest) -> dict[str, Any]:
    """拆分主题:将指定事件移出并创建新主题。"""
    from app.analysis.topic_cluster import split_topic as _st

    new_id = _st(topic_id, req.event_ids)
    if new_id is None:
        raise HTTPException(status_code=400, detail="拆分失败")
    return {"status": "split", "new_topic_id": new_id}


@router.post("/topics/{topic_id}/reorder", response_model=StatusResponse)
def reorder_topic_events(topic_id: int, req: ReorderTopicRequest) -> dict[str, str]:
    """重排主题内事件顺序。"""
    from app.analysis.topic_cluster import reorder_topic_events as _ro

    if not _ro(topic_id, req.event_ids):
        raise HTTPException(status_code=400, detail="顺序必须恰好包含主题内所有事件且不能重复")
    return {"status": "reordered"}


def _session_exists(session_id: int) -> bool:
    from app.db.entities import RecordingSession
    from app.db.session import get_session

    with get_session() as db:
        return db.get(RecordingSession, session_id) is not None


@router.post("/sessions/{session_id}/cluster", response_model=JobAcceptedResponse)
async def cluster_session_candidates(session_id: int, request: Request) -> dict[str, Any]:
    """把整场候选主题聚类（含 LLM 调用）提交至后台作业。"""
    from app.web.services.background_jobs import web_job_manager
    from app.web.services.review_workflow import review_actor

    if not await run_sync(partial(_session_exists, session_id)):
        raise HTTPException(status_code=404, detail="录制场次不存在")
    actor, _ = review_actor(request)
    job = await web_job_manager.enqueue(
        "topic_cluster",
        {"session_id": session_id},
        label=f"场次 #{session_id} 主题聚类",
        owner=actor,
        dedup_key=f"topic-cluster:{session_id}",
    )
    return {"status": "accepted", "job": job}
