from __future__ import annotations

from typing import TYPE_CHECKING

from app.clipping.drafts import input_fingerprint
from app.core.configuration import read_notification_configuration
from app.core.settings_store import current_bool
from app.db.entities import AppSetting, FinalClip, HighlightCandidate
from app.notify._flash import live_room

if TYPE_CHECKING:
    from sqlmodel import Session

    from app.jobs.contracts import JobData


def enabled(db: Session, candidate: HighlightCandidate) -> bool:
    """确认和发送都要求快报、上传授权及直播状态持续有效。"""
    if candidate.highlight_score < 0.9:
        return False
    config = read_notification_configuration(db)
    return (
        config.notify_enabled
        and config.notify_flash_enabled
        and current_bool(db, "biliup_enabled")
        and live_room(db, candidate) is not None
    )


def flash_source_matches(db: Session, job: JobData, clip_id: int, fingerprint: str | None) -> bool:
    """只允许提交管理员确认的同一段成片，撤销审核或修改边界后授权失效。"""
    row = db.get(AppSetting, f"flash:confirmed:v1:{job['id']}:{job['attempt']}")
    clip = db.get(FinalClip, clip_id)
    if row is None or clip is None or clip.candidate_id != job["payload"]["candidate_id"]:
        return False
    candidate = db.get(HighlightCandidate, clip.candidate_id)
    return (
        candidate is not None
        and enabled(db, candidate)
        and fingerprint is not None
        and row.value == f"{clip_id}:{input_fingerprint(db, clip.candidate_id)}:{fingerprint}"
    )
