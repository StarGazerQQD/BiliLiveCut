"""成品剪辑."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.core.media_usage import media_reference_scope
from app.web.contracts import (
    ClipItem,
    ClipSubmissionResponse,
    ManualUploadConfirmResponse,
    StatusResponse,
)
from app.web.services import clips as clips_service

_MAX_QUERY_LIMIT = 500
_MAX_QUERY_DAYS = 365


def _clamp(v, lo, hi):
    return max(lo, min(v, hi))


router = APIRouter()


@router.get("/clips", response_model=list[ClipItem])
def get_clips(
    limit: int = 50,
    offset: int = Query(default=0, ge=0),
    session_id: int | None = Query(default=None, gt=0),
    unknown_session: bool = False,
    q: str = Query(default="", max_length=500),
    status: str | None = None,
) -> list[dict[str, Any]]:
    """返回成品切片列表。"""
    limit = _clamp(limit, 1, _MAX_QUERY_LIMIT)
    if session_id is not None and unknown_session:
        raise HTTPException(status_code=422, detail="场次筛选与未关联场次不能同时使用")
    return clips_service.list_clips(
        limit=limit,
        offset=offset,
        session_id=session_id,
        unknown_session=unknown_session,
        q=q,
        status=status,
    )


@router.post("/clips/{clip_id}/publish", response_model=ClipSubmissionResponse, response_model_exclude_unset=True)
async def publish_clip(clip_id: int, request: Request) -> dict[str, Any]:
    """人工发布:置 ready 并导出待上传清单;上传模块开启时入队上传。"""
    from app.web.services.review_workflow import review_actor

    actor, _ = review_actor(request)
    try:
        return await clips_service.submit_publication(clip_id, actor)
    except clips_service.ClipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/clips/{clip_id}/confirm-manual-upload", response_model=ManualUploadConfirmResponse)
@media_reference_scope()
def confirm_manual_upload(
    clip_id: int,
    platform: str | None = None,
    submission_id: str | None = None,
    published_url: str | None = None,
    upload_task_id: int | None = None,
    publish_generation: int | None = None,
) -> dict[str, Any]:
    """V0.1.12.7: 确认手动上传完成, 将 FinalClip 标记为 PUBLISHED。

    ManualUploader 导出清单后, FinalClip 不会自动标记为 PUBLISHED。
    用户需在前端确认已完成手动投稿, 然后调用此接口完成状态更新。

    :param clip_id: FinalClip.id。
    :param platform: 投稿平台 (如 bilibili)。
    :param submission_id: 稿件号 (如 BV 号)。
    :param published_url: 已发布链接。
    :param upload_task_id: 通过预约行核对的目标任务。
    :param publish_generation: 该任务的投稿代次。
    :returns: 操作结果。
    """
    import json as _json

    from loguru import logger as _log

    from app.db.entities import (
        ClipStatus,
        FinalClip,
        SystemLog,
        UploadStatus,
        UploadTask,
        utcnow,
    )
    from app.db.session import get_session
    from app.pipeline.stale_recovery import complete_confirmed_publication, publication_matches_task
    from app.publishing.state_machine import (
        begin_publish_write_transaction,
        can_transition_attempt,
        transition_clip_published,
        transition_upload_task,
    )
    from app.web.services.publishing import manual_confirmation_records

    with get_session() as db:
        begin_publish_write_transaction(db)
        clip = db.get(FinalClip, clip_id)
        if clip is None:
            raise HTTPException(status_code=404, detail="切片不存在")
        if clip.status == ClipStatus.REJECTED:
            raise HTTPException(status_code=409, detail="已拒绝的成片不能确认投稿")
        submission_id = (submission_id or "").strip() or None
        try:
            uploads, attempts, tasks = manual_confirmation_records(
                db,
                clip_id,
                submission_id,
                platform,
                upload_task_id=upload_task_id,
                publish_generation=publish_generation,
            )
        except clips_service.ClipConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        transition_clip_published(clip)
        db.add(clip)
        if not uploads and submission_id:
            # 仅导出清单时没有上传任务，保存用户确认的稿件号，不虚构远程调用次数。
            db.add(UploadTask(clip_id=clip_id, uploader="manual", status=UploadStatus.SUCCESS, remote_id=submission_id))
        generations = {u.id: u.publish_generation for u in uploads}
        for upload in uploads:
            placeholder = upload.uploader == "manual" and upload.remote_id == "manual"
            if upload.status == UploadStatus.SUCCESS and (not submission_id or (upload.remote_id and not placeholder)):
                continue
            transition_upload_task(
                upload,
                UploadStatus.SUCCESS,
                remote_id=submission_id or upload.remote_id,
                clear_claim=True,
                updated_at=utcnow(),
            )
            db.add(upload)
        for attempt in attempts:
            # 保留历次明确失败的事实，只结算当前代次尚待人工核对的请求。
            if generations.get(attempt.upload_task_id) != attempt.publish_generation:
                continue
            if attempt.status in {UploadStatus.RECONCILIATION_REQUIRED, "remote_result_unknown"} and (
                can_transition_attempt(attempt.status, UploadStatus.SUCCESS)
            ):
                attempt.status = UploadStatus.SUCCESS
                attempt.remote_id = submission_id or attempt.remote_id
                attempt.remote_url = published_url or attempt.remote_url
                attempt.error_message = None
                attempt.error_type = None
                attempt.finished_at = utcnow()
                db.add(attempt)
        for task in tasks:
            if not publication_matches_task(db, task, clip):
                _log.warning("人工投稿与分段任务不匹配 task_id={} clip_id={}", task.id, clip_id)
                continue
            if complete_confirmed_publication(task):
                db.add(task)

        # 日志记录
        db.add(
            SystemLog(
                level="INFO",
                module="web",
                event="manual_upload_confirmed",
                message=f"clip={clip_id} 手动上传已确认",
                context_json=_json.dumps(
                    {
                        "clip_id": clip_id,
                        "platform": platform,
                        "submission_id": submission_id,
                        "published_url": published_url,
                    }
                )
                if (platform or submission_id or published_url)
                else None,
            )
        )

    _log.info("manual_upload_confirmed: clip={} platform={} submission_id={}", clip_id, platform, submission_id)
    return {"status": "published", "clip_id": clip_id}


@router.post("/clips/{clip_id}/reject", response_model=StatusResponse)
def reject_clip(clip_id: int) -> dict[str, str]:
    """拒绝成品切片。"""
    try:
        clips_service.reject_clip(clip_id)
    except clips_service.ClipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "rejected"}
