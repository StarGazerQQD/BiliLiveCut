# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Literal, Self
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlmodel import Session, select

from app.analysis.source_history import original_session
from app.db.entities import AppSetting, LiveRoom, RecordingSession
from app.db.library_identity import media_library_id

REVISION = "knowledge:v1:revision:"
LOCATOR = "knowledge:v1:locator:"
AUTOMATIC = "knowledge:v1:automatic"
ScopeKind = Literal["global", "creator", "room", "session", "user"]
Category = Literal["evidence", "relation", "knowledge", "feedback"]
EntryForm = Literal["statement", "definition", "alias", "occurrence"]
Decision = Literal["pending", "confirmed", "withdrawn"]


class KnowledgeConflict(ValueError):
    """该记录已被其他操作更新。"""


class MissingKnowledgeScope(ValueError):
    """当前素材缺少可核对的归属。"""


class VocabularyTerm(BaseModel):
    """标准词用于识别提示；可选的误写仅用于识别后的文本替换。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    term: str = Field(min_length=1, max_length=200)
    variant: str | None = Field(default=None, min_length=1, max_length=200)


class Scope(BaseModel):
    """名称可变，检索仅使用归属标识。"""

    kind: ScopeKind
    key: str
    label: str | None = None


class Evidence(BaseModel):
    """不可变引用只使用原库身份，本机行号另存并在重建时映射。"""

    root: str
    kind: Literal["audio", "chat"]
    revision: str | None = None
    observed_at: AwareDatetime | None = None
    chat_text: str | None = None


class Statement(BaseModel):
    """同一主题的解释、别名和出现记录分别保存。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    topic: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=8000)
    category: Category = "knowledge"
    form: EntryForm = "statement"
    vocabulary: VocabularyTerm | None = None
    effective_from: AwareDatetime | None = None
    effective_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def valid_interval(self) -> Self:
        """有效区间使用包含起点、不含终点的时间范围。"""
        if self.effective_from and self.effective_until and self.effective_until <= self.effective_from:
            raise ValueError("截止时刻必须晚于开始时刻")
        if self.vocabulary and self.category != "knowledge":
            raise ValueError("只有知识条目可以登记转写词条")
        return self


class Version(BaseModel):
    """每次人工决定追加一个有序版本，保留生成来源与操作人。"""

    entry: str
    sequence: int = Field(ge=1)
    scope: Scope
    statement: Statement
    evidence: list[Evidence]
    origin: Literal["manual", "model"]
    operation: str | None = None
    decision: Decision
    action: Literal["create", "propose", "confirm", "correct", "withdraw"]
    actor: str | None
    recorded_at: AwareDatetime


def stable_id(*parts: str) -> str:
    """区分包含相同分隔符的不同身份，适用于知识和原片位置索引。"""
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def scope_for(db: Session, kind: ScopeKind, sid: int | None, actor: str, *, initialize: bool = False) -> Scope:
    """按平台账号、房间、原始场次或当前登录用户隔离。"""
    if kind == "global":
        return Scope(kind=kind, key="global")
    if kind == "user":
        library = media_library_id(db, create=initialize)
        return Scope(kind=kind, key=stable_id(library, actor) if library else "", label=actor)
    session = db.get(RecordingSession, sid) if sid is not None else None
    room = db.get(LiveRoom, session.room_id) if session else None
    if session is None or room is None:
        raise MissingKnowledgeScope("请选择一个已有场次以确定归属")
    if kind == "creator":
        from app.recording.metadata import SessionMetadata, read_metadata

        meta = read_metadata(db, f"session_metadata:{sid}", SessionMetadata)
        if meta is None or not meta.uploader_id:
            raise MissingKnowledgeScope("本场缺少平台确认的主播账号，可使用房间或场次范围")
        return Scope(
            kind=kind, key=stable_id(room.platform, meta.uploader_id), label=f"{room.platform} · {meta.uploader_id}"
        )
    if kind == "room":
        saved = db.get(AppSetting, f"source_room:{room.id}")
        if saved:
            from app.sources.rooms import room_source

            source = room_source(room, db)
            return Scope(
                kind=kind,
                key=stable_id(source.platform, source.source_id),
                label=f"{source.platform} · {source.source_id}",
            )
        if room.platform == "bilibili" and room.room_id is not None:
            return Scope(
                kind=kind, key=stable_id(room.platform, str(room.room_id)), label=f"{room.platform} · {room.room_id}"
            )
        raise ValueError("缺少可核对的房间身份，可使用场次范围")
    identity = original_session(db, session, room)
    library = identity.library_id or media_library_id(db, create=initialize)
    if library is None:
        raise MissingKnowledgeScope("媒体库尚未登记来源身份")
    return Scope(
        kind=kind,
        key=stable_id(library, identity.namespace),
        label=f"{library[:8]} · {identity.original_session_id or sid}",
    )


def automatic_enabled(db: Session) -> bool:
    """自动积累由本库的管理员开启，未设置时关闭。"""
    setting = db.get(AppSetting, AUTOMATIC)
    return setting is not None and setting.value == "true"


def set_automatic(db: Session, enabled: bool) -> None:
    """开关与后台写入在同一个媒体库事务中串行生效。"""
    row = db.get(AppSetting, AUTOMATIC) or AppSetting(key=AUTOMATIC)
    row.value = "true" if enabled else "false"
    db.add(row)


def versions(db: Session, entry: str) -> list[Version]:
    """按提交顺序读取不可变历史。"""
    prefix = f"{REVISION}{entry}:"
    rows = db.exec(
        select(AppSetting.value).where(AppSetting.key.between(prefix, prefix + "~")).order_by(AppSetting.key)
    )
    return [Version.model_validate_json(value) for value in rows]


def _append(db: Session, version: Version) -> Version:
    db.add(AppSetting(key=f"{REVISION}{version.entry}:{version.sequence:016d}", value=version.model_dump_json()))
    db.flush()
    return version


def create_entry(
    db: Session,
    scope: Scope,
    statement: Statement,
    evidence: list[Evidence],
    *,
    actor: str | None,
    operation: str | None = None,
) -> Version:
    """模型重复分析同一素材和结论时保留既有人工决定。"""
    if statement.vocabulary and scope.kind not in {"creator", "session"}:
        raise ValueError("转写词条只支持本场或已确认的主播账号")
    if (statement.category == "evidence" or statement.form == "occurrence") and not evidence:
        raise ValueError("证据和出现记录必须关联原片或弹幕")
    if statement.category == "relation" and len({s.root for s in evidence}) < 2:
        raise ValueError("关系记录需要至少两项独立来源")
    entry = uuid4().hex
    sequence = 1
    if operation is not None:
        if not evidence:
            raise ValueError("自动积累必须记录直接来源")
        entry = stable_id(scope.kind, scope.key, statement.topic, evidence[0].root)
        prior = versions(db, entry)
        if prior:
            latest = prior[-1]
            if latest.decision != "pending" or any(item.operation == operation for item in prior):
                return latest
            if latest.statement == statement and latest.evidence == evidence:
                return latest
            sequence = latest.sequence + 1
    return _append(
        db,
        Version(
            entry=entry,
            sequence=sequence,
            scope=scope,
            statement=statement,
            evidence=evidence,
            origin="manual" if operation is None else "model",
            operation=operation,
            decision="pending",
            action="create" if sequence == 1 else "propose",
            actor=actor,
            recorded_at=datetime.now(UTC),
        ),
    )


def decide(
    db: Session,
    entry: str,
    expected: int,
    action: Literal["confirm", "correct", "withdraw"],
    actor: str,
    correction: Statement | None = None,
) -> Version:
    """显式确认或撤销，旧版本或其他用户的偏好不能被覆盖。"""
    history = versions(db, entry)
    if not history or (
        history[-1].scope.kind == "user" and history[-1].scope.key != scope_for(db, "user", None, actor).key
    ):
        raise KeyError(entry)
    current = history[-1]
    if current.sequence != expected:
        raise KnowledgeConflict("记录已更新，请核对最新版本后重试")
    if (action == "correct") != (correction is not None):
        raise ValueError("纠正操作必须提供修订后的内容")
    if correction and (correction.category, correction.form) != (current.statement.category, current.statement.form):
        raise ValueError("纠正不能改变记录类型")
    if correction and correction.vocabulary and current.scope.kind not in {"creator", "session"}:
        raise ValueError("转写词条只支持本场或已确认的主播账号")
    if current.decision == "withdrawn":
        raise KnowledgeConflict("此记录已撤销，请保留历史并另行创建新记录")
    if action == "confirm" and current.decision == "confirmed":
        return current
    return _append(
        db,
        current.model_copy(
            update={
                "sequence": expected + 1,
                "action": action,
                "actor": actor,
                "statement": correction or current.statement,
                "recorded_at": datetime.now(UTC),
                "decision": "withdrawn" if action == "withdraw" else "confirmed",
            }
        ),
    )
