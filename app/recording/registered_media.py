# ruff: noqa: D100
from __future__ import annotations

import json
from pathlib import Path

from sqlmodel import Session

from app.core.paths import resolve_storage_path
from app.db.entities import AppSetting, RawSegment
from app.recording.session_storage import LOCATION_PREFIX, OWNER_PREFIX


class TranscriptMediaError(RuntimeError):
    """登记的原始媒体无法读取或导出。"""


class TranscriptMediaIdentityError(TranscriptMediaError):
    """现有文件不能证实属于登记场次。"""


def transcription_media(db: Session, segment: RawSegment) -> Path:
    """核对有存储登记的原片，旧库中未登记目录的素材沿用其原始引用。"""
    sid = segment.session_id
    if (
        db.get(AppSetting, f"{OWNER_PREFIX}{sid}") is not None
        or db.get(AppSetting, f"{LOCATION_PREFIX}{sid}") is not None
    ):
        return registered_media(db, segment)
    return resolve_storage_path(segment.file_path)


def registered_media(db: Session, segment: RawSegment) -> Path:
    """按场次存储与历史登记核对归属后返回真实原片。"""
    from app.core.config import settings
    from app.recording.session_storage import (
        LEGACY_FILE_PREFIX,
        StorageIdentityError,
        get_locations,
        managed_media_root,
    )

    reference = segment.file_path
    try:
        raw_root = managed_media_root(db, segment.session_id)
        registered = db.get(AppSetting, f"{LEGACY_FILE_PREFIX}{segment.session_id}:{segment.id}")
        legacy_file = Path(registered.value) if registered else None
        layout = get_locations(db, segment.session_id)
        root = Path(settings.storage_root)
        flat_root = layout.base(layout.raw, root)
        if raw_root == flat_root:
            local = db.get(AppSetting, f"local_source:{segment.session_id}")
            import_id = json.loads(local.value).get("import_id") if local else None
            raw_root = (
                layout.import_dir(import_id, root) / "segments"
                if import_id
                else layout.media_root(segment.session_id, root)
            )
            if Path(reference).name and resolve_storage_path(reference).parent == flat_root:
                legacy_file = resolve_storage_path(reference)
    except StorageIdentityError as exc:
        raise TranscriptMediaIdentityError("原片存储目录身份不符") from exc
    except (OSError, ValueError) as exc:
        raise TranscriptMediaError("原片存储目录不可用或场次身份不符") from exc

    try:
        source = resolve_storage_path(reference)
    except ValueError as exc:
        raise TranscriptMediaError("原始片段路径无效") from exc
    if not source.is_relative_to(raw_root) and source != legacy_file:
        raise TranscriptMediaIdentityError("原始片段不在受控录像目录内")
    if not source.is_file():
        raise TranscriptMediaError("原始片段文件不存在")
    return source
