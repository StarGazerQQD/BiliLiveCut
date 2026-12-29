"""候选审核."""

from __future__ import annotations

from functools import partial
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.execution import run_sync
from app.db.candidate_origin import is_chronicle_key
from app.db.entities import CandidateStatus
from app.db.job_store import require_candidate_identity
from app.web.contracts import (
    BatchCandidatesResponse,
    CandidateItem,
    JobAcceptedResponse,
    StatusResponse,
)
from app.web.services import candidates as candidates_service
from app.web.services import clips as clips_service

_MAX_QUERY_LIMIT = 500
_MAX_QUERY_DAYS = 365


def _clamp(v, lo, hi):
    return max(lo, min(v, hi))


class DecisionNote(BaseModel):
    """编辑可在快速或批量审核时说明同一目标与原因。"""

    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=2000)
    goal: str | None = Field(default=None, max_length=200)


class BatchRequest(DecisionNote):
    """批量审批/发布/删除请求体。"""

    model_config = ConfigDict(extra="forbid")

    candidate_ids: list[int]
    action: Literal["approve", "reject", "reject_low", "publish", "delete"]
    triage_revisions: dict[str, str] = Field(default_factory=dict, max_length=200)

    @field_validator("candidate_ids")
    @classmethod
    def _non_empty(cls, v):
        if not v:
            raise ValueError("candidate_ids")
        if len(v) > 200:
            raise ValueError("too many")
        return v


router = APIRouter()


@router.get("/candidates", response_model=list[CandidateItem])
def get_candidates(limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
    """返回高光候选列表。"""
    limit = _clamp(limit, 1, _MAX_QUERY_LIMIT)
    return candidates_service.list_candidates(limit=limit, status=status)


def _approval_context(candidate_id: int) -> tuple[str, str] | None:
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None:
            return None
        if is_chronicle_key(candidate.dedup_hash):
            raise HTTPException(409, "编年史请在成片页审核")
        identity = require_candidate_identity(db, candidate_id)
        source_label = source_identities_for_sessions(db, [candidate.session_id]).get(
            candidate.session_id, unknown_source_identity()
        )["source_label"]
        return identity, source_label


@router.post("/candidates/{candidate_id}/approve", response_model=JobAcceptedResponse)
async def approve_candidate(candidate_id: int, request: Request, note: DecisionNote | None = None) -> dict[str, Any]:
    """把候选批准出片提交到后台作业。"""
    from app.web.services.background_jobs import web_job_manager
    from app.web.services.review_workflow import review_actor

    context = await run_sync(partial(_approval_context, candidate_id))
    if context is None:
        raise HTTPException(status_code=404, detail="候选不存在")
    identity, source_label = context
    actor, _ = review_actor(request)
    job = await web_job_manager.enqueue(
        "candidate_render",
        {
            "candidate_id": candidate_id,
            "candidate_identity": identity,
            "reviewed_by": actor,
            **(note.model_dump(exclude_none=True) if note else {}),
        },
        label=f"{source_label} · 候选 #{candidate_id} 批准出片",
        owner=actor,
        dedup_key=f"candidate-render:{candidate_id}",
    )
    return {"status": "accepted", "job": job}


@router.post("/candidates/{candidate_id}/reject", response_model=StatusResponse)
def reject_candidate(candidate_id: int, request: Request, note: DecisionNote | None = None) -> dict[str, str]:
    """拒绝候选。"""
    from app.web.services.review_workflow import review_actor

    actor, _ = review_actor(request)
    try:
        candidates_service.set_candidate_status(
            candidate_id,
            CandidateStatus.REJECTED,
            reviewed_by=actor,
            **(note.model_dump(exclude_none=True) if note else {}),
        )
    except candidates_service.CandidateInUseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "rejected"}


@router.delete("/candidates/{candidate_id}", response_model=StatusResponse)
def remove_candidate(candidate_id: int) -> dict[str, str]:
    """删除候选。"""
    try:
        candidates_service.delete_candidate(candidate_id)
    except candidates_service.CandidateInUseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "deleted"}


@router.post("/candidates/batch", response_model=BatchCandidatesResponse, response_model_exclude_unset=True)
async def batch_candidates(request: BatchRequest, http_request: Request) -> dict[str, Any]:
    """批量审核/发布/删除候选(V0.1.8 P0)。

    :param request: 包含 candidate_ids 和 action。
    :returns: 各候选操作结果。
    """
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    if request.action == "reject_low" and len(set(request.candidate_ids)) != len(request.candidate_ids):
        raise HTTPException(422, "低置信批量操作不接受重复编号")
    for cid in request.candidate_ids:
        try:
            if request.action == "approve":
                from app.web.services.background_jobs import web_job_manager
                from app.web.services.review_workflow import review_actor

                context = await run_sync(partial(_approval_context, cid))
                if context is None:
                    raise ValueError(f"候选不存在: id={cid}")
                identity, source_label = context
                actor, _ = review_actor(http_request)
                job = await web_job_manager.enqueue(
                    "candidate_render",
                    {
                        "candidate_id": cid,
                        "candidate_identity": identity,
                        "reviewed_by": actor,
                        **request.model_dump(include={"reason", "goal"}, exclude_none=True),
                    },
                    label=f"{source_label} · 候选 #{cid} 批准出片",
                    owner=actor,
                    dedup_key=f"candidate-render:{cid}",
                )
                results.append({"candidate_id": cid, "status": "accepted", "job_id": job["id"]})
            elif request.action == "reject_low":
                from app.web.routers.review_router import ReviewSubmitRequest, _submit_review_sync

                await run_sync(
                    partial(
                        _submit_review_sync,
                        cid,
                        http_request,
                        ReviewSubmitRequest(decision="rejected", reason="低置信假高能", goal=request.goal),
                        expected_triage=request.triage_revisions.get(str(cid), ""),
                    )
                )
                results.append({"candidate_id": cid, "status": "rejected"})
            elif request.action == "reject":
                from app.web.services.review_workflow import review_actor

                actor, _ = review_actor(http_request)
                await run_sync(
                    partial(
                        candidates_service.set_candidate_status,
                        cid,
                        CandidateStatus.REJECTED,
                        reviewed_by=actor,
                        **request.model_dump(include={"reason", "goal"}, exclude_none=True),
                    )
                )
                results.append({"candidate_id": cid, "status": "rejected"})
            elif request.action == "publish":
                from app.web.services.review_workflow import review_actor

                actor, _ = review_actor(http_request)
                result = await clips_service.submit_publication(cid, actor, candidate=True)
                results.append({"candidate_id": cid, **result})
            elif request.action == "delete":
                await run_sync(partial(candidates_service.delete_candidate, cid))
                results.append({"candidate_id": cid, "status": "deleted"})
            else:
                raise HTTPException(status_code=400, detail=f"未知操作: {request.action}")
        except (ValueError, HTTPException) as exc:
            failures.append({"candidate_id": cid, "error": str(exc)})
    return {"success": results, "failed": failures}
