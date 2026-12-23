# ruff: noqa: D100
from __future__ import annotations

from sqlmodel import Session, select

from app.db.entities import HighlightCandidate, IntroTemplate, LiveRoom, RecordingSession
from app.recording.metadata import session_title_at


def title_card_inputs(db: Session, candidate: HighlightCandidate | None) -> tuple[IntroTemplate, dict[str, str]] | None:
    """渲染与恢复校验共用默认模板和录制时刻，避免依赖渲染机器的当前日期。"""
    template = db.exec(
        select(IntroTemplate).where(IntroTemplate.is_default == True).order_by(IntroTemplate.id)  # noqa: E712
    ).first()
    if template is None or not (
        (template.intro_enabled and template.intro_text) or (template.outro_enabled and template.outro_text)
    ):
        return None
    start = candidate.start_ts if candidate is not None else None
    session = db.get(RecordingSession, candidate.session_id) if candidate is not None else None
    room = db.get(LiveRoom, session.room_id) if session is not None and session.room_id else None
    return template, {
        "date": start.date().isoformat() if start else "",
        "time": start.strftime("%H:%M") if start else "",
        "streamer_name": (room.uploader_name or "") if room else "",
        "game_name": "",
        "room_title": (session_title_at(db, candidate.session_id, start) or "") if candidate else "",
    }
