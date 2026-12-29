from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import HTTPException
from pydantic import JsonValue
from sqlmodel import select

from app.clipping._preview import peak_window
from app.clipping.approved_sources import has_approval_history
from app.clipping.drafts import input_fingerprint
from app.db import job_store
from app.db.candidate_origin import is_chronicle_key
from app.db.entities import (
    CandidateStatus,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    ReviewStatus,
    SegmentTask,
    TaskStatus,
    UploadStatus,
)
from app.db.session import get_session
from app.publishing._flash import enabled
from app.web.services.review_workflow import (
    FLASH_REASON,
    has_review_draft,
    push_history,
    release_event,
    require_edit_claim,
)

if TYPE_CHECKING:
    from datetime import datetime

    from sqlmodel import Session

    from app.jobs.context import JobContext


def offer(db: Session, candidate: HighlightCandidate, event: HighlightEvent) -> str | None:
    """管理员只能接管待审或自动批准且尚未进入渲染队列的候选。"""
    if (
        candidate.id is None
        or is_chronicle_key(candidate.dedup_hash)
        or candidate.status not in {CandidateStatus.PENDING, CandidateStatus.APPROVED}
        or event.candidate_id != candidate.id
        or event.session_id != candidate.session_id
        or has_review_draft(event.features_json)
        or not enabled(db, candidate)
        or db.exec(select(FinalClip.id).where(FinalClip.candidate_id == candidate.id)).first() is not None
    ):
        return None
    task = db.exec(
        select(SegmentTask).where(SegmentTask.candidate_id == candidate.id).order_by(SegmentTask.created_at.desc())
    ).first()
    if task is not None and (task.event_id not in (None, event.id) or task.claimed_by or task.lease_token):
        return None
    if event.review_status == ReviewStatus.PENDING:
        if (
            candidate.status == CandidateStatus.APPROVED
            and event.review_by != "auto"
            or task is not None
            and task.stage not in {TaskStatus.CANDIDATE_CREATED, TaskStatus.AWAITING_REVIEW}
            or has_approval_history(db, candidate)
        ):
            return None
    elif not (
        event.review_status == ReviewStatus.APPROVED_SOLO
        and event.review_by == "auto"
        and candidate.status == CandidateStatus.APPROVED
        and task is not None
        and task.event_id == event.id
        and task.stage in {TaskStatus.APPROVED, TaskStatus.APPROVED_WAITING_RENDER}
    ):
        return None
    try:
        peak_window(candidate, event)
    except ValueError:
        return None
    return input_fingerprint(db, candidate.id)


def check_request(cid: int, revision: str, actor: str) -> str:
    """提交前核对候选、当前编辑版本和领取人。"""
    with get_session() as db:
        candidate = db.get(HighlightCandidate, cid)
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == cid)).first()
        if candidate is None or event is None or offer(db, candidate, event) != revision:
            raise HTTPException(409, "闪切条件已改变，请重新打开当前候选")
        require_edit_claim(event, actor, "admin")
        return job_store.require_candidate_identity(db, cid)


@dataclass
class FlashApproval:
    """将管理员的单次确认绑定到峰值区间、渲染结果和上传执行代次。"""

    context: JobContext
    revision: str
    approved: str | None = None

    def prepare(
        self, db: Session, event: HighlightEvent, task: SegmentTask | None, actor: str
    ) -> tuple[datetime, datetime]:
        """在人工出片领取事务内复核和保存审批历史。"""
        job = job_store.require_running(db, self.context.token)
        job_store.check_flash_conflict(db, job)
        c = db.get(HighlightCandidate, event.candidate_id)
        if (
            job["type"] != "flash_publish"
            or job["owner"] != actor
            or job["payload"]["candidate_id"] != event.candidate_id
            or job["payload"]["revision"] != self.revision
            or c is None
            or offer(db, c, event) != self.revision
        ):
            raise ValueError("闪切来源或审核已变化，请重新确认")
        require_edit_claim(event, actor, "admin")
        if event.review_status == ReviewStatus.APPROVED_SOLO:
            from app.pipeline.approval import render_approval_error

            if task is None or render_approval_error(db, task):
                raise ValueError("原自动批准已失效，请先人工复核")
        push_history(db, event, c, action="flash_publish", actor=actor)
        release_event(event, actor, "admin")
        start, end = peak_window(c, event)
        event.adjusted_start_ts, event.adjusted_end_ts = start, end
        if task is not None:
            import json

            from app.pipeline.task_context import load_task_context

            context = load_task_context(task.context_json)
            context["flash_manual_candidate"] = c.id
            task.context_json = json.dumps(context, ensure_ascii=False, allow_nan=False)
        return start, end


def publish_flash(ctx: JobContext, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """渲染确认区间，先登记确切成片，再交给常规投稿预检及回执恢复。"""
    from app.db.entities import ClipStatus
    from app.publishing.copywriter import export_manifest
    from app.publishing.uploader import enqueue_and_upload
    from app.web.services.candidates import approve_candidate_sync
    from app.web.services.clips import _editable_clip

    cid = payload["candidate_id"]
    assert type(cid) is int
    approval = FlashApproval(ctx, str(payload["revision"]))
    with get_session() as db:
        actor = job_store.require_running(db, ctx.token)["owner"]
    ctx.report(5, "正在复核峰值与管理员确认")
    clip_id = approve_candidate_sync(
        cid,
        reviewed_by=actor,
        reason=FLASH_REASON,
        flash=approval,
        progress_callback=ctx.report,
        cancel_check=ctx.cancelled,
    )
    if clip_id is None:
        raise ValueError("闪切未生成成片")
    with get_session() as db:
        clip = _editable_clip(db, clip_id, flash_attempt=ctx.token)
        job_store.require_running(db, ctx.token)
        candidate = db.get(HighlightCandidate, cid)
        if (
            candidate is None
            or clip.candidate_id != cid
            or not enabled(db, candidate)
            or input_fingerprint(db, cid) != approval.approved
        ):
            raise ValueError("闪切出片后审核或投稿授权已改变，已保留成片")
        clip.status = ClipStatus.READY
        db.add(clip)
    ctx.report(96, "正在检查成片与投稿权限")
    export_manifest(clip_id)
    task = enqueue_and_upload(clip_id, job_attempt=ctx.token)
    if task.status != UploadStatus.SUCCESS:
        raise RuntimeError(f"闪切尚未确认发布，请核对成片 #{clip_id} 投稿任务 #{task.id}（{task.status}）")
    return {"candidate_id": cid, "clip_id": clip_id, "task_id": task.id, "status": task.status}
