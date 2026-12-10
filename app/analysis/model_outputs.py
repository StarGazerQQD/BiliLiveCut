# ruff: noqa: D100
from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.db.entities import AppSetting

OutputKind = Literal["hotspot", "segment", "segment-summary", "session-summary"]
OutputTarget = tuple[int, OutputKind, int]


class OutputIssue(BaseModel):
    """问题位置使用原始 JSON 字段名和从零开始的数组下标。"""

    location: list[str | int] = Field(default_factory=list)
    reason: str
    status: Literal["resolved", "needs_review"] = "needs_review"


class ModelOutput(BaseModel):
    """按素材、操作和步骤保存供用户查看的输出。"""

    kind: OutputKind
    target_id: int
    operation_id: str
    stage: str
    phase: Literal["final", "prior_attempt"] = "final"
    number: int
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status: Literal["validated", "needs_review", "no_body"]
    body: str | None
    issues: list[OutputIssue]

    def storage_key(self, session_id: int) -> str:
        """按同一业务操作的请求序号和阶段区分各次输出。"""
        return f"{output_prefix(session_id, self.kind, self.target_id)}{self.operation_id}:{self.number}:{self.stage}"


def output_prefix(session_id: int, kind: OutputKind | None = None, target_id: int | None = None) -> str:
    """使用分隔符区分编号相似的对象。"""
    prefix = f"model_output:v1:{session_id}:"
    if kind is not None:
        prefix += f"{kind}:"
        if target_id is not None:
            prefix += f"{target_id}:"
    return prefix


def read_outputs(
    db: Session, session_id: int, kind: OutputKind | None, target_id: int | None, offset: int, limit: int
) -> list[ModelOutput]:
    """按时间分页读回私有正文，兼容尚无校验记录的历史素材。"""
    prefix = output_prefix(session_id, kind, target_id)
    rows = db.exec(
        select(AppSetting)
        .where(AppSetting.key.between(prefix, prefix + "~"))
        .order_by(AppSetting.updated_at.desc(), AppSetting.key.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    return [ModelOutput.model_validate_json(row.value) for row in rows]
