# ruff: noqa: D100
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, text
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Session, select

from app.core.recording_storage import RecordingStorage
from app.db.entities import AppSetting, Danmaku, LiveRoom

IMPORT_PREFIX = "recording_import:"
STAGING_PREFIX = "import_staging:v1:"
STAGED_SESSIONS = f"SELECT json_extract(value, '$.session_id') FROM app_settings WHERE key GLOB '{STAGING_PREFIX}*'"


def visible_comments() -> ColumnElement[bool]:
    """只排除正在分批写入的导入，兼容没有场次行的历史弹幕。"""
    return Danmaku.session_id.not_in(text(f"({STAGED_SESSIONS})"))


def next_room_id(db: Session) -> int:
    """在房间写事务内跳过尚未发布的本地来源编号。"""
    pending = db.exec(
        select(func.max(func.json_extract(AppSetting.value, "$.room_id"))).where(AppSetting.key_prefix(STAGING_PREFIX))
    ).one()
    return max(pending or 0, db.exec(select(func.max(LiveRoom.id))).one() or 0) + 1


class ImportRequest(BaseModel):
    """创建导入时的文件声明；服务端从不接受客户端本地路径。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    title: str = Field(min_length=1, max_length=200)
    video_name: str = Field(min_length=1, max_length=255)
    comments_name: str | None = Field(default=None, min_length=1, max_length=255)
    offset_s: float = Field(default=0, ge=-604800, le=604800)
    request_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class ImportRecord(ImportRequest):
    """版本化导入清单，session_id 与全部分析输入在同一事务中公开。"""

    version: Literal[1] = 1
    id: str
    owner: str
    created_at: datetime
    video_uploaded: bool = False
    comments_uploaded: bool = False
    sealed: bool = False
    job_id: str | None = None
    session_id: int | None = None
    segment_count: int | None = None
    comment_count: int | None = None
    duration_s: float | None = None
    warnings: list[str] = Field(default_factory=list)
    locations: RecordingStorage = Field(default_factory=RecordingStorage, exclude=True)

    def uploads_complete(self) -> bool:
        """检查声明的所有输入是否已上传。"""
        return self.video_uploaded and (self.comments_name is None or self.comments_uploaded)

    def storage_json(self) -> str:
        """持久化时保留导入目录，公开响应仍排除本机路径。"""
        return json.dumps(
            {**self.model_dump(mode="json"), "locations": self.locations.model_dump()}, ensure_ascii=False
        )


def save_import(db: Session, record: ImportRecord) -> None:
    """在调用方事务内保存清单。"""
    key = IMPORT_PREFIX + record.id
    row = db.get(AppSetting, key) or AppSetting(key=key)
    row.value = record.storage_json()
    row.updated_at = datetime.now(UTC)
    db.add(row)


def get_import(import_id: str, db: Session | None = None) -> ImportRecord:
    """读取严格格式的导入记录，不对缺失或损坏数据伪造成功。"""
    if len(import_id) != 32 or any(char not in "0123456789abcdef" for char in import_id):
        raise ValueError("导入编号无效")
    if db is None:
        # 离线检索和评测只引用可见性条件，不应初始化应用引擎及目录。
        from app.db.session import get_session

        with get_session() as connection:
            return get_import(import_id, connection)
    row = db.get(AppSetting, IMPORT_PREFIX + import_id)
    if row is None:
        raise LookupError("导入记录不存在")
    record = ImportRecord.model_validate_json(row.value)
    if record.id != import_id:
        raise ValueError("导入清单编号不一致")
    return record
