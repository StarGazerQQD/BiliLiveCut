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


class ImportPart(BaseModel):
    """同一场次内的单个视频和配套弹幕，仅接受文件名。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    video_name: str = Field(min_length=1, max_length=255)
    comments_name: str | None = Field(default=None, min_length=1, max_length=255)


class ImportRequest(ImportPart):
    """首个视频沿用原字段，后续视频严格按声明顺序拼接。"""

    title: str = Field(min_length=1, max_length=200)
    extra_parts: list[ImportPart] = Field(default_factory=list, max_length=99)
    hardlink: bool = False
    offset_s: float = Field(default=0, ge=-604800, le=604800)
    request_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")

    def parts(self) -> list[ImportPart]:
        """按播放顺序返回所有视频声明。"""
        return [ImportPart(video_name=self.video_name, comments_name=self.comments_name), *self.extra_parts]

    def files(self) -> dict[str, str]:
        """使用与客户端路径无关的固定键管理每份上传。"""
        names = {}
        for i, part in enumerate(self.parts()):
            suffix = f"_{i}" if i else ""
            names["video" + suffix] = part.video_name
            if part.comments_name:
                names["comments" + suffix] = part.comments_name
        return names

    def has_comments(self) -> bool:
        """判断任一分段是否声明了弹幕。"""
        return any(part.comments_name for part in self.parts())


class FileReceipt(BaseModel):
    """只记录已刷盘、可以恢复的字节数与分片摘要。"""

    received: int = Field(gt=0)
    total: int = Field(gt=0)
    chain: str = ""
    link_stamp: str = ""
    modified: int | None = None


class ImportRecord(ImportRequest):
    """版本化导入清单，session_id 与全部分析输入在同一事务中公开。"""

    version: Literal[1] = 1
    id: str
    owner: str
    created_at: datetime
    video_uploaded: bool = False
    comments_uploaded: bool = False
    receipts: dict[str, FileReceipt] = Field(default_factory=dict)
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
        return self.video_uploaded and (not self.has_comments() or self.comments_uploaded)

    def uploaded(self, key: str) -> bool:
        """查询单文件确认状态，兼容仅有汇总状态的历史清单。"""
        receipt = self.receipts.get(key)
        if receipt is not None:
            return receipt.received == receipt.total
        return not self.extra_parts and (self.video_uploaded if key == "video" else self.comments_uploaded)

    def acknowledge(self, key: str, receipt: FileReceipt) -> None:
        """更新一个文件的进度并重算该类输入的完成状态。"""
        self.receipts[key] = receipt
        kind = key.partition("_")[0]
        complete = all(self.uploaded(name) for name in self.files() if name.startswith(kind))
        if kind == "video":
            self.video_uploaded = complete
        else:
            self.comments_uploaded = complete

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
