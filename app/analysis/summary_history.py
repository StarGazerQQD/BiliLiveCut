# ruff: noqa: D100
from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, Field
from sqlmodel import Session, select

from app.analysis.source_history import SUMMARY_PREFIX, ensure_history
from app.db.batches import key_batches
from app.db.entities import AppSetting, Transcript

if TYPE_CHECKING:
    from app.analysis.segment_summary import MemoryItem, SegmentSummaryClaim


class ConsumedSource(BaseModel):
    """冻结操作消费的来源角色、修订及证据根。"""

    role: Literal["target", "history", "following", "memory"]
    segment_id: int
    revision: str | None
    roots: list[str] = Field(default_factory=list)


class FrozenSummary(BaseModel):
    """不可变的模型输入依据与成功产出，不保存运行租约。"""

    operation: str
    stage: Literal["compact", "summary"]
    available_at: AwareDatetime
    summary: str | None = None
    sources: list[ConsumedSource]
    input_memory: list[dict[str, object]]
    output_memory: list[dict[str, object]]
    parent_operation: str | None = None
    compact_operation: str | None = None


def save_consumption(
    db: Session,
    claim: SegmentSummaryClaim,
    stage: Literal["compact", "summary"],
    memory: list[MemoryItem],
    history: list[int],
    output_memory: list[MemoryItem],
    summary: str | None = None,
) -> None:
    """只有实际完成的模型步骤写入，同一操作的重复提交复用原始时间和输入记录。"""
    step = claim.step
    prefix = f"{SUMMARY_PREFIX}{step.session_id}:{step.segment_id}:"
    key = f"{prefix}{step.operation_id}:{stage}"
    if db.get(AppSetting, key):
        return
    sources = [
        ConsumedSource(role="history", segment_id=c.segment_id, revision=None)
        for c in claim.prefix[:-1]
        if c.segment_id in history
    ]
    sources.extend(
        ConsumedSource(role="memory", segment_id=i, revision=None)
        for i in dict.fromkeys(i for item in memory for i in item.source_ids)
    )
    if stage == "summary":
        sources.append(ConsumedSource(role="target", segment_id=step.segment_id, revision=None))
        sources.extend(
            ConsumedSource(role="following", segment_id=c.segment_id, revision=None) for c in claim.following
        )
    by_segment: dict[int, list[ConsumedSource]] = {}
    for source in sources:
        by_segment.setdefault(source.segment_id, []).append(source)
    for batch in key_batches(by_segment):
        for transcript in db.exec(select(Transcript).where(Transcript.segment_id.in_(batch))):
            revisions = ensure_history(db, transcript)
            if revisions:
                current = revisions[-1]
                for source in by_segment[transcript.segment_id]:
                    source.revision, source.roots = current.id, sorted(current.chains())
    frozen = FrozenSummary(
        operation=step.operation_id,
        stage=stage,
        available_at=datetime.now(UTC),
        summary=summary,
        sources=sources,
        input_memory=[item.model_dump() for item in memory],
        output_memory=[item.model_dump() for item in output_memory],
        parent_operation=claim.parent_operation,
        compact_operation=step.operation_id
        if stage == "summary" and db.get(AppSetting, f"{prefix}{step.operation_id}:compact")
        else None,
    )
    db.add(AppSetting(key=key, value=frozen.model_dump_json()))
    db.flush()
    if stage == "summary":
        from app.analysis.knowledge_sources import accumulate_summary

        accumulate_summary(db, step.session_id, frozen)


def frozen_summaries(db: Session, session_id: int, segment_id: int) -> list[FrozenSummary]:
    """按成功保存顺序读取压缩和分段摘要的不可变记录。"""
    prefix = f"{SUMMARY_PREFIX}{session_id}:{segment_id}:"
    rows = db.exec(select(AppSetting.value).where(AppSetting.key.between(prefix, prefix + "~")))
    return sorted(
        (FrozenSummary.model_validate_json(row) for row in rows),
        key=lambda item: (item.available_at, item.operation, item.stage),
    )
