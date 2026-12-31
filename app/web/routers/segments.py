"""录制转写."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask

from app.analysis.editorial_samples import SampleSplit, assign, split_for
from app.web.contracts import (
    DanmakuOverviewResponse,
    RecordingSessionItem,
    RetranscribeResponse,
    SessionActionRequestedResponse,
    SessionHistoryItem,
    SessionTimelineItem,
    SessionTitlesResponse,
    TranscriptCorrectionResponse,
    TranscriptItem,
    UnlinkedSessionHistoryItem,
)
from app.web.editorial_contracts import EditorialTimelineResponse
from app.web.media_response import MediaFileResponse
from app.web.services import dashboard as dashboard_service
from app.web.services import rooms as rooms_service
from app.web.services import transcripts as transcripts_service
from app.web.services.editorial_selection import SelectionRequest, select_candidates
from app.web.services.session_directories import DirectoryKind, SessionDirectories, session_directories
from app.web.services.source_replay import ReplayMode, ReplayTimeError, SourceReplay, replay
from app.web.services.transcripts import (
    TranscriptMediaError,
    TranscriptNotFoundError,
    TranscriptRetranscribeConflict,
)

_MAX_QUERY_LIMIT = 500
_MAX_QUERY_DAYS = 365


def _clamp(v, lo, hi):
    return max(lo, min(v, hi))


router = APIRouter()


_AliasTerm = Annotated[str, Field(min_length=1, max_length=80)]


class TranscriptCorrectionRequest(BaseModel):
    """人工转写纠错请求。"""

    model_config = ConfigDict(extra="forbid")

    corrected_text: str = Field(min_length=1, max_length=200_000)
    aliases: dict[_AliasTerm, _AliasTerm] = Field(default_factory=dict, max_length=500)
    learn_dictionary: bool = True
    scope: Literal["segment", "session", "creator"] | None = None
    expected_revision: str | None = Field(default=None, min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=500)
    source_message_ids: list[int] = Field(default_factory=list, max_length=32)


class ReanalysisRequest(BaseModel):
    """场次重分析请求。"""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="manual", min_length=1, max_length=200)
    retranscribe: bool = False


@router.get("/recording", response_model=list[RecordingSessionItem])
def get_recording() -> list[dict[str, Any]]:
    """返回录制会话状态列表。"""
    return rooms_service.recording_status()


@router.get("/sessions/timeline", response_model=list[SessionTimelineItem])
def get_session_timelines(
    limit: int = 30, room_db_id: int | None = None, session_id: int | None = None
) -> list[dict[str, Any]]:
    """返回最近录制场次的高光时间线概览。"""
    from app.web.services.timeline import list_session_timelines

    return list_session_timelines(limit=limit, room_db_id=room_db_id, session_id=session_id)


@router.get("/sessions/history", response_model=list[SessionHistoryItem | UnlinkedSessionHistoryItem])
def get_session_history(
    limit: int | None = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    kind: Literal["transcripts", "clips"] | None = None,
    q: str = Query(default="", max_length=500),
    status: str | None = None,
) -> list[dict[str, Any]]:
    """返回全部录制场次及转写、弹幕数量，供历史列表选择。"""
    return transcripts_service.list_recording_session_history(limit=limit, offset=offset, kind=kind, q=q, status=status)


@router.get("/sessions/{session_id}/timeline", response_model=EditorialTimelineResponse)
def get_session_timeline(session_id: int, include_rejected: bool = False) -> dict[str, Any]:
    """返回指定录制场次的 GMT+8 高光时间轴。"""
    from app.web.services.timeline import get_session_timeline as load_timeline

    try:
        return load_timeline(session_id, include_rejected=include_rejected)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/open-storage-directory")
def open_session_storage_directory(
    request: Request, session_id: int, kind: DirectoryKind | None = None
) -> SessionDirectories:
    """返回场次目录，仅本机控制台可请求打开所选位置。"""
    try:
        return session_directories(session_id, kind, allow_desktop=getattr(request.state, "allow_desktop", False))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/titles", response_model=SessionTitlesResponse)
def get_session_titles(session_id: int) -> dict[str, object]:
    """返回标题快照及按观测顺序保存的变化记录。"""
    from sqlmodel import select

    from app.db.entities import AppSetting, RecordingSession
    from app.db.session import get_session
    from app.recording.metadata import SessionMetadata, TitleObservation, read_metadata

    with get_session() as db:
        if db.get(RecordingSession, session_id) is None:
            raise HTTPException(status_code=404, detail="场次不存在")
        snapshot = read_metadata(db, f"session_metadata:{session_id}", SessionMetadata)
        rows = db.exec(
            select(AppSetting)
            .where(AppSetting.key_prefix(f"session_title_change:{session_id}:"))
            .order_by(AppSetting.key)
        ).all()
        changes = []
        for row in rows:
            observation = read_metadata(db, row.key, TitleObservation)
            if observation:
                changes.append(observation.model_dump(mode="json"))
        return {"snapshot": snapshot.model_dump(mode="json") if snapshot else None, "changes": changes}


@router.post("/sessions/{session_id}/editorial-selections")
def edit_session_selection(session_id: int, payload: SelectionRequest, request: Request) -> list[int]:
    """从场次时间线补选、合并或拆分候选，产生独立的待审核记录。"""
    from app.db.session import get_session

    with get_session(operation="editorial_selection") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            return select_candidates(db, session_id, payload, str(getattr(request.state, "auth_user", "local-admin")))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc


@router.get("/sessions/{session_id}/editorial-sample")
def editorial_sample(session_id: int) -> SampleSplit | None:
    """读取本场编辑反馈的用途。"""
    from app.db.entities import RecordingSession
    from app.db.session import get_session

    with get_session() as db:
        if db.get(RecordingSession, session_id) is None:
            raise HTTPException(404, "场次不存在")
        return split_for(db, session_id)


@router.put("/sessions/{session_id}/editorial-sample")
def assign_editorial_sample(session_id: int, split: SampleSplit) -> SampleSplit:
    """在首次审核前固定本场样本用途。"""
    from app.db.session import get_session

    with get_session(operation="editorial_sample") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            return assign(db, session_id, split)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc


@router.get("/sessions/{session_id}/danmaku-archive")
def download_danmaku_archive(session_id: int) -> StreamingResponse:
    """Download complete JSONL records up to a fixed boundary, including during capture."""
    from app.db.entities import RecordingSession
    from app.db.session import get_session
    from app.recording.danmaku_archive import open_archive_snapshot

    with get_session() as db:
        if db.get(RecordingSession, session_id) is None:
            raise HTTPException(status_code=404, detail="场次不存在")
    try:
        stream, size = open_archive_snapshot(session_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="本场尚未生成弹幕原始档") from exc
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="弹幕档案路径不可用") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="暂时无法读取弹幕原始档") from exc

    def chunks() -> Iterator[bytes]:
        try:
            remaining = size
            while remaining:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            stream.close()

    return StreamingResponse(
        chunks(),
        media_type="application/x-ndjson",
        headers={
            "Content-Length": str(size),
            "Content-Disposition": f'attachment; filename="danmaku-session-{session_id}.jsonl"',
        },
        background=BackgroundTask(stream.close),
    )


@router.post("/sessions/{session_id}/retry-failed-summaries", response_model=SessionActionRequestedResponse)
def retry_failed_segment_summaries(session_id: int) -> dict[str, int | bool]:
    """单独补做本场失败的分段摘要，不触发转写和整场重新分析。"""
    from app.analysis.segment_summary import retry_failed_summaries

    try:
        return {"session_id": session_id, "requested": retry_failed_summaries(session_id)}
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="无法登记补做，请核对分段摘要开关和模型配置") from exc


@router.post("/sessions/{session_id}/timeline-summary", response_model=SessionActionRequestedResponse)
def regenerate_session_timeline_summary(session_id: int) -> dict[str, int | bool]:
    """使当前整场总结失效，并持久化重新生成请求。"""
    from app.analysis.session_summary import request_session_timeline_summary

    try:
        requested = request_session_timeline_summary(
            session_id,
            reason="manual_regenerate",
            force=True,
            renew_budget=True,
        )
        return {"session_id": session_id, "requested": requested}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/transcripts", response_model=list[TranscriptItem])
def get_transcripts(
    limit: int = 30,
    session_id: int | None = Query(default=None, gt=0),
    offset: int = Query(default=0, ge=0),
    unknown_session: bool = False,
    q: str = Query(default="", max_length=500),
) -> list[dict[str, Any]]:
    """返回全局最近或指定场次的转写文本。"""
    limit = _clamp(limit, 1, _MAX_QUERY_LIMIT)
    if session_id is not None and unknown_session:
        raise HTTPException(status_code=422, detail="场次筛选与未关联场次不能同时使用")
    return transcripts_service.list_transcripts(
        limit=limit,
        session_id=session_id,
        offset=offset,
        unknown_session=unknown_session,
        q=q,
    )


@router.get("/transcripts/{transcript_id}/source-mp4")
def export_transcript_source_mp4(transcript_id: int) -> MediaFileResponse:
    """无损导出转写对应的源 TS，并确保 MP4 从首个真实视频帧开始。"""
    from app.web.services.transcripts import remux_transcript_source

    try:
        output = remux_transcript_source(transcript_id)
    except TranscriptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TranscriptMediaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return MediaFileResponse(
        str(output),
        media_type="video/mp4",
        filename=output.name,
        content_disposition_type="attachment",
    )


@router.get("/sessions/{session_id}/segments/{segment_id}/evidence")
def get_source_replay(
    session_id: int, segment_id: int, mode: ReplayMode = "current", at: AwareDatetime | None = None
) -> SourceReplay:
    """选择当前、当时或采用后续校正的分段来源记录。"""
    try:
        return replay(session_id, segment_id, mode, at)
    except TranscriptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReplayTimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/segments/{segment_id}/source")
def get_segment_source(session_id: int, segment_id: int) -> MediaFileResponse:
    """按场次和分段定位已登记的原片，用于受鉴权的可跳转播放。"""
    try:
        path = transcripts_service.play_segment_source(session_id, segment_id)
    except TranscriptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TranscriptMediaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return MediaFileResponse(path, media_type="video/webm" if path.suffix.lower() == ".webm" else "video/mp4")


@router.post(
    "/transcripts/{transcript_id}/retranscribe",
    response_model=RetranscribeResponse,
    response_model_exclude_unset=True,
)
def retranscribe_transcript(transcript_id: int) -> dict[str, int]:
    """安全清理旧自动分析结果并重新排队识别。"""
    try:
        return transcripts_service.retranscribe_transcript(transcript_id)
    except TranscriptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TranscriptRetranscribeConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.patch("/transcripts/{transcript_id}", response_model=TranscriptCorrectionResponse)
def correct_transcript(
    transcript_id: int,
    payload: TranscriptCorrectionRequest,
    request: Request,
) -> dict[str, Any]:
    """保存人工纠错、回流房间词典并安全重排场次分析。"""
    actor = str(getattr(request.state, "auth_user", "local-admin"))
    try:
        return transcripts_service.correct_transcript(
            transcript_id,
            payload.corrected_text,
            aliases=payload.aliases,
            learn_dictionary=payload.learn_dictionary,
            actor=actor,
            source_message_ids=payload.source_message_ids,
            scope=payload.scope,
            expected_revision=payload.expected_revision,
            reason=payload.reason,
        )
    except TranscriptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TranscriptRetranscribeConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/reanalyze", response_model=SessionActionRequestedResponse)
def reanalyze_session(session_id: int, payload: ReanalysisRequest) -> dict[str, int | bool]:
    """持久化重分析请求；旧流水线稳定后整场重排，且保留人工成果。"""
    from app.analysis.reanalysis import request_session_reanalysis

    try:
        requested = request_session_reanalysis(
            session_id,
            reason=payload.reason,
            retranscribe=payload.retranscribe,
            explicit=True,
        )
        return {"session_id": session_id, "requested": requested}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/danmaku", response_model=DanmakuOverviewResponse)
def get_danmaku(
    limit: int = 50,
    session_id: int | None = None,
    session_limit: int = Query(50, ge=1, le=200),
    session_offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """返回最近弹幕与各会话弹幕热度统计。

    :param limit: 返回的最近弹幕条数。
    :param session_id: 仅查询指定会话(可选)。
    :param session_limit: 场次分页大小，与最近弹幕条数分别处理。
    :param session_offset: 按场次编号倒序翻页的起点。
    """
    limit = _clamp(limit, 1, _MAX_QUERY_LIMIT)
    return dashboard_service.danmaku_overview(
        limit=limit, session_id=session_id, session_limit=session_limit, session_offset=session_offset
    )
