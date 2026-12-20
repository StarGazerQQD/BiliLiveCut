"""Publishing."""

from __future__ import annotations

import json
from typing import Any

from sqlmodel import select

from app.db.entities import FinalClip, UploadStatus, UploadTask
from app.db.session import get_session
from app.publishing.uploader import confirmed_upload


def list_uploads(limit: int = 50) -> list[dict[str, Any]]:
    """列出上传任务(按更新时间降序)。

    :param limit: 数量上限。
    :returns: 上传任务字典列表。
    """
    with get_session() as db:
        rows = db.exec(
            select(UploadTask, confirmed_upload())
            .outerjoin(FinalClip, FinalClip.id == UploadTask.clip_id)
            .order_by(UploadTask.updated_at.desc())
            .limit(limit)
        ).all()
    return [
        {
            "id": t.id,
            "clip_id": t.clip_id,
            "uploader": t.uploader,
            "status": UploadStatus.MANUAL_EXPORT_READY
            if t.uploader == "manual" and t.status == UploadStatus.SUCCESS and not confirmed
            else t.status,
            "attempts": t.attempts,
            "publish_generation": t.publish_generation,
            "created_at": t.created_at,
            "updated_at": t.updated_at,
            "remote_id": None if t.uploader == "manual" and t.remote_id == "manual" else t.remote_id,
            "last_error": t.last_error,
            "precheck": json.loads(t.precheck_json) if t.precheck_json else None,
        }
        for t, confirmed in rows
    ]
