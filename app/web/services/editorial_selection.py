# ruff: noqa: D100
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlmodel import Session, select

from app.analysis.knowledge import scope_for, stable_id
from app.analysis.timeline import datetime_epoch
from app.clipping.core import validate_clip_boundary
from app.core.config import settings
from app.db.candidate_origin import is_chronicle_key
from app.db.entities import HighlightCandidate, HighlightEvent
from app.recording.source_location import recorded_segment_end, session_maps
from app.web.services.review_workflow import add_audit, claim_state


class SelectionRequest(BaseModel):
    """时间均相对场次时间线原点；合并和拆分保留原候选。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    operation_id: UUID
    action: Literal["add", "split", "merge"]
    reason: str = Field(min_length=1, max_length=500)
    goal: str | None = Field(default=None, max_length=200)
    parents: list[int] = Field(default_factory=list, max_length=16)
    start_s: float | None = Field(default=None, ge=0)
    end_s: float | None = Field(default=None, ge=0)
    cut_s: float | None = Field(default=None, ge=0)
    adjacent_only: bool = False

    @model_validator(mode="after")
    def check_ranges(self) -> Self:
        """每个动作只接受与其含义相符的编号和时间。"""
        if len(set(self.parents)) != len(self.parents) or any(i <= 0 for i in self.parents):
            raise ValueError("父候选编号必须是互不重复的正整数")
        if self.adjacent_only and self.action != "merge":
            raise ValueError("只有合并允许限制相邻片段")
        if self.action == "add":
            if self.parents or self.cut_s is not None or self.start_s is None or self.end_s is None:
                raise ValueError("人工补选需要开始和结束时间")
        elif self.start_s is not None or self.end_s is not None:
            raise ValueError("合并或拆分时请使用原候选的边界")
        elif self.action == "split" and (len(self.parents) != 1 or self.cut_s is None):
            raise ValueError("拆分需要一个候选和切点")
        elif self.action == "merge" and (len(self.parents) < 2 or self.cut_s is not None):
            raise ValueError("合并需要至少两个候选")
        return self


def select_candidates(db: Session, sid: int, request: SelectionRequest, actor: str) -> list[int]:
    """在同一事务校验原片覆盖、保存派生候选、来源和编辑意见。"""
    media = session_maps(db, [sid]).get(sid)
    if media is None:
        raise ValueError("场次不存在")
    operation = stable_id(scope_for(db, "session", sid, actor, initialize=True).key, actor, str(request.operation_id))
    fingerprint = stable_id(request.model_dump_json(exclude=set() if request.adjacent_only else {"adjacent_only"}))
    keys = [f"editor:{operation}:{i}" for i in range(2 if request.action == "split" else 1)]
    saved = db.exec(
        select(HighlightCandidate)
        .where(HighlightCandidate.dedup_hash.in_(keys))
        .order_by(HighlightCandidate.dedup_hash)
    ).all()
    if saved:
        if len(saved) != len(keys) or any(
            c.session_id != sid
            or json.loads(c.features_json or "{}").get("editor_selection", {}).get("input") != fingerprint
            for c in saved
        ):
            raise ValueError("此操作编号已用于另一项编辑")
        return [c.id for c in saved if c.id is not None]
    starts, ends, sources = [], [], []
    for cid in request.parents:
        candidate = db.get(HighlightCandidate, cid)
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == cid)).first()
        if candidate is None or event is None or candidate.session_id != sid or event.session_id != sid:
            raise ValueError("父候选不存在或属于其他场次")
        if is_chronicle_key(candidate.dedup_hash):
            raise ValueError("编年史首段不能用于单片的合并或拆分")
        claim = claim_state(event)
        if claim["active"] and claim["claimed_by"] != actor:
            raise ValueError("父候选正由另一位审核者编辑")
        sources.append(media.candidate_key(candidate))
        starts.append(datetime_epoch(event.adjusted_start_ts or candidate.start_ts) - media.origin)
        ends.append(datetime_epoch(event.adjusted_end_ts or candidate.end_ts) - media.origin)
    if request.action == "add":
        assert request.start_s is not None and request.end_s is not None
        ranges = [(request.start_s, request.end_s)]
    elif request.action == "merge":
        if request.adjacent_only:
            spans = sorted(zip(starts, ends, strict=True))
            last = spans[0][1]
            for start, end in spans[1:]:
                if start - last > 8:
                    raise ValueError("快速合并只接受相互重叠或间隔不超过 8 秒的相邻片段")
                last = max(last, end)
        ranges = [(min(starts), max(ends))]
    else:
        assert request.cut_s is not None
        ranges = [(starts[0], request.cut_s), (request.cut_s, ends[0])]
    result = []
    for (lo, hi), key in zip(ranges, keys, strict=True):
        if not media.max_ends or max(lo, hi) > media.max_ends[-1] - media.origin:
            raise ValueError("所选边界超过本场录像范围")
        start, end = (datetime.fromtimestamp(media.origin + t, UTC) for t in (lo, hi))
        segments = validate_clip_boundary(
            sid,
            start,
            end,
            max_duration_s=settings.clip_max_duration_s,
            candidate_id=request.parents[0] if request.action == "split" else None,
        )
        peak = start + (end - start) / 2
        segment = next(
            s
            for s in segments
            if s.start_ts
            and (finish := recorded_segment_end(s))
            and datetime_epoch(s.start_ts) <= peak.timestamp() < datetime_epoch(finish)
        )
        details = {
            "action": request.action,
            "input": fingerprint,
            "parents": sources,
            "actor": actor,
            "reason": request.reason,
            "goal": request.goal,
            "range_s": [lo, hi],
        }
        candidate = HighlightCandidate(
            session_id=sid,
            start_ts=start,
            end_ts=end,
            peak_ts=peak,
            dedup_hash=key,
            reason=request.reason,
            features_json=json.dumps({"editor_selection": details}, ensure_ascii=False),
        )
        db.add(candidate)
        db.flush()
        assert candidate.id is not None
        db.add(
            HighlightEvent(
                candidate_id=candidate.id,
                session_id=sid,
                segment_id=segment.id,
                raw_start_ts=start,
                raw_end_ts=end,
                review_by=actor if request.adjacent_only else "auto",
            )
        )
        add_audit(db, actor=actor, action=request.action, candidate_id=candidate.id, details=details)
        result.append(candidate.id)
    return result
