# ruff: noqa: D100
from __future__ import annotations

from typing import Literal

from sqlmodel import Session, select

from app.analysis.knowledge import MissingKnowledgeScope, scope_for
from app.db.candidate_origin import is_chronicle_candidate, is_chronicle_event
from app.db.entities import AppSetting, HighlightCandidate, HighlightEvent, ReviewStatus, ThresholdFeedback

SampleSplit = Literal["tuning", "holdout"]
PREFIX = "editorial_sample:v1:"


def split_for(db: Session, sid: int) -> SampleSplit | None:
    """使用原始场次身份查询分组，未登记的旧素材保留未知。"""
    try:
        scope = scope_for(db, "session", sid, "")
    except MissingKnowledgeScope:
        return None
    row = db.get(AppSetting, PREFIX + scope.key)
    if row is None:
        return None
    if row.value not in {"tuning", "holdout"}:
        raise ValueError("编辑样本分组记录无效")
    return row.value


def assign(db: Session, sid: int, split: SampleSplit) -> SampleSplit:
    """调用方在写事务内预登记，一场直播一旦分组便不能混入另一组。"""
    scope = scope_for(db, "session", sid, "", initialize=True)
    existing = split_for(db, sid)
    if existing:
        if existing != split:
            raise ValueError("本场已分组，无法更改历史样本用途")
        return existing
    if split == "holdout":
        reviewed = db.exec(
            select(HighlightEvent.id).where(
                HighlightEvent.session_id == sid,
                HighlightEvent.review_status != ReviewStatus.PENDING,
                ~is_chronicle_event(),
            )
        ).first()
        learned = db.exec(
            select(ThresholdFeedback.id)
            .join(HighlightCandidate, ThresholdFeedback.candidate_id == HighlightCandidate.id)
            .where(HighlightCandidate.session_id == sid, ~is_chronicle_candidate())
        ).first()
        if reviewed is not None or learned is not None:
            raise ValueError("已有审核或训练记录，请选尚未审核的场次作为留出样本")
    db.add(AppSetting(key=PREFIX + scope.key, value=split))
    db.flush()
    return split
