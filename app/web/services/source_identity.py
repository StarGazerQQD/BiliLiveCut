"""直播来源身份解析。

把录制会话关联到直播间，并为 Web API 提供稳定、统一的主播与房间标签。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypedDict

from sqlmodel import Session, select

from app.db.batches import key_batches, settings_by_key
from app.db.entities import LiveRoom, RecordingSession
from app.db.session import get_session
from app.recording.metadata import RoomMetadata, SessionMetadata, decode_metadata, metadata_state
from app.sources.rooms import source_ids_for_rooms


class SourceIdentity(TypedDict):
    """一个录制会话对应的直播来源信息。"""

    room_db_id: int | None
    room_id: int | None
    platform: str | None
    source_id: str | None
    uploader_name: str | None
    room_title: str | None
    source_label: str
    session_title: str | None
    title_snapshot: dict[str, object] | None
    title_state: str


def source_identities_for_sessions(
    db: Session,
    session_ids: Iterable[int],
) -> dict[int, SourceIdentity]:
    """批量解析会话来源，避免候选和任务列表逐行查询数据库。

    :param db: 当前数据库会话。
    :param session_ids: 要解析的录制会话 ID。
    :returns: ``session_id -> SourceIdentity`` 映射。
    """
    ids = sorted(set(session_ids))
    if not ids:
        return {}

    sessions = [
        s for batch in key_batches(ids) for s in db.exec(select(RecordingSession).where(RecordingSession.id.in_(batch)))
    ]
    room_db_ids = sorted({session.room_id for session in sessions})
    rooms = [r for batch in key_batches(room_db_ids) for r in db.exec(select(LiveRoom).where(LiveRoom.id.in_(batch)))]
    room_by_id = {room.id: room for room in rooms}
    source_ids = source_ids_for_rooms(db, rooms)
    snapshot_rows = settings_by_key(db, (f"session_metadata:{sid}" for sid in ids))
    snapshots = {key: decode_metadata(key, row.value, SessionMetadata) for key, row in snapshot_rows.items()}
    active_rooms = {
        s.room_id
        for s in sessions
        if (snap := snapshots.get(f"session_metadata:{s.id}")) and snap.last_title and not snap.ended_at
    }
    metadata = settings_by_key(db, (f"room_metadata:{rid}" for rid in active_rooms))

    result: dict[int, SourceIdentity] = {}
    for session in sessions:
        if session.id is None:
            continue
        room = room_by_id.get(session.room_id)
        uploader_name = room.uploader_name.strip() if room and room.uploader_name else None
        room_title = room.title.strip() if room and room.title else None
        public_room_id = room.room_id if room else None
        source_id = source_ids.get(session.room_id)
        snapshot = snapshots.get(f"session_metadata:{session.id}")
        title_state = "unavailable"
        if snapshot and snapshot.last_title:
            if snapshot.ended_at:
                title_state = "frozen" if snapshot.observed_at else "stale"
            elif room:
                row = metadata.get(f"room_metadata:{room.id}")
                info = decode_metadata(row.key, row.value, RoomMetadata) if row else None
                title_state = metadata_state(info or RoomMetadata(), room.title)
        primary = (
            uploader_name or room_title or (f"房间 {public_room_id}" if public_room_id is not None else "未知来源")
        )
        suffix = (
            f" · 房间 {public_room_id}" if public_room_id is not None and primary != f"房间 {public_room_id}" else ""
        )
        result[session.id] = {
            "room_db_id": room.id if room else session.room_id,
            "room_id": public_room_id,
            "platform": room.platform if room else None,
            "source_id": source_id,
            "uploader_name": uploader_name,
            "room_title": room_title,
            "source_label": f"{primary}{suffix}",
            "session_title": snapshot.last_title if snapshot else None,
            "title_snapshot": snapshot.model_dump(mode="json") if snapshot else None,
            "title_state": title_state,
        }
        if room is not None and room.platform == "local":
            result[session.id].update(
                source_label=f"本地录播 · {room_title or '未命名'}",
                session_title=room_title,
                title_state="local",
            )
        elif room is not None and room.platform != "bilibili":
            name = uploader_name or room_title or "直播间"
            result[session.id]["source_label"] = f"{room.platform} · {name} · {source_id or '身份未知'}"
    return result


def unknown_source_identity() -> SourceIdentity:
    """返回关联数据缺失时的显式来源占位。"""
    return {
        "room_db_id": None,
        "room_id": None,
        "platform": None,
        "source_id": None,
        "uploader_name": None,
        "room_title": None,
        "source_label": "未知来源",
        "session_title": None,
        "title_snapshot": None,
        "title_state": "unavailable",
    }


def attach_session_sources(records: list[dict[str, object]]) -> None:
    """给 Web 记录附上所属场次的来源，保留记录自身的标题和字段。"""
    ids = {value for row in records if type(value := row.get("session_id")) is int}
    if not ids:
        return
    with get_session() as db:
        sources = source_identities_for_sessions(db, ids)
    for row in records:
        session_id = row.get("session_id")
        if type(session_id) is int:
            row["source"] = sources.get(session_id, unknown_source_identity())
