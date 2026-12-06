# ruff: noqa: D100
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, TypeAdapter
from sqlmodel import Session, SQLModel, select

from app.analysis.editorial_provenance import canonical_hash
from app.analysis.editorial_review_sources import MediaWindow, media_file_identity, media_snapshot_is_current
from app.analysis.knowledge import KnowledgeConflict, stable_id
from app.analysis.reanalysis_policy import event_protection_reason
from app.analysis.reanalysis_targets import ReanalysisTarget, target_media_bounds, target_protection
from app.analysis.source_history import SourceAddress, source_address
from app.analysis.timeline import datetime_epoch
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    Danmaku,
    HighlightCandidate,
    HighlightEvent,
    HotspotEvent,
    RawSegment,
    ReviewStatus,
    Transcript,
)
from app.recording.source_location import session_maps

PREFIX = "editorial_version:v1:"
_SCORES = ("rule_score", "llm_score", "highlight_score", "reason", "features_json")
_CANDIDATE = (*_SCORES, "start_ts", "end_ts", "peak_ts", "status")
_EVENT = (
    *_SCORES,
    "raw_start_ts",
    "raw_end_ts",
    "adjusted_start_ts",
    "adjusted_end_ts",
    "asr_text",
    "review_reason",
    "review_status",
    "danmaku_explain_json",
)
_HOTSPOT = ("title", "summary", "category", "clip_score", "semantic_confidence", "features_json")


class MachineState(BaseModel):
    """只保存本次重评可能更新的机器字段，复核人及任务租约由原记录管理。"""

    candidate: dict[str, JsonValue] | None
    event: dict[str, JsonValue] | None
    hotspot: dict[str, JsonValue] | None
    hotspot_linked: bool
    window: dict[str, JsonValue] | None


class Edition(BaseModel):
    """一版可核查的机器结果，以及在当前媒体库寻找该结果的编号。"""

    group: str
    revision: int = Field(ge=1)
    target: ReanalysisTarget
    source: SourceAddress
    evidence: str
    before_evidence: str | None
    candidate_created: datetime | None
    before: MachineState
    after: MachineState
    at: datetime
    actor: str
    restored: int | None = None

    def remap(self, sid: int, offsets: dict[str, int]) -> Edition:
        """仅转换本机外键，保留版本引用、原始媒体身份及冻结的结果。"""
        t = self.target
        seg = t.segment_id + offsets["raw_segments"]
        source = t.source_id + offsets["hotspot_events"] if t.kind == "hotspot" else seg
        cid = t.candidate_id + offsets["highlight_candidates"] if t.candidate_id else None
        eid = t.event_id + offsets["highlight_events"] if t.event_id else None
        key = f"hotspot:{source}" if t.kind == "hotspot" else f"segment:{seg}:{datetime_epoch(t.peak_ts):.6f}"
        return self.model_copy(
            update={
                "target": t.model_copy(
                    update={
                        "session_id": sid,
                        "segment_id": seg,
                        "source_id": source,
                        "candidate_id": cid,
                        "event_id": eid,
                        "key": key,
                    }
                )
            }
        )


class ComparedResult(BaseModel):
    """供界面比较的评分、决定、边界与说明。"""

    status: str | None = None
    score: float | None = None
    reason: str | None = None
    start: str | None = None
    end: str | None = None
    verdict: str | None = None


class EditionView(BaseModel):
    """同一原片位置的历史版本及其恢复所需的当前序号。"""

    group: str
    revision: int
    latest: int
    before_verifiable: bool
    actor: str
    at: datetime
    segment: int
    peak: datetime
    before: ComparedResult
    after: ComparedResult
    restored: int | None


def _fields(row: SQLModel | None, names: tuple[str, ...]) -> dict[str, JsonValue] | None:
    return row.model_dump(mode="json", include=set(names)) if row is not None else None


def _window(db: Session, target: ReanalysisTarget) -> tuple[AppSetting | None, list[dict[str, JsonValue]], int | None]:
    row = db.get(AppSetting, f"editorial_segment:{target.segment_id}")
    windows = json.loads(row.value)["windows"] if row else []
    index = next(
        (
            i
            for i, w in enumerate(windows)
            if datetime_epoch(datetime.fromisoformat(w["peak_ts"])) == datetime_epoch(target.peak_ts)
        ),
        None,
    )
    return row, windows, index


def capture(db: Session, t: ReanalysisTarget) -> MachineState:
    """读取单一目标的当前状态，分段内的其他峰值各有自己的版本。"""
    candidate = db.get(HighlightCandidate, t.candidate_id) if t.candidate_id else None
    event = db.get(HighlightEvent, t.event_id) if t.event_id else None
    hotspot = db.get(HotspotEvent, t.source_id) if t.kind == "hotspot" else None
    window = None
    if t.kind == "segment":
        _, windows, index = _window(db, t)
        if index is not None:
            window = dict(windows[index])
            cid = window.pop("candidate_id", None)
            if cid is not None and cid != t.candidate_id:
                raise KnowledgeConflict("峰值已经关联其他候选")
            window["linked"] = cid is not None
    return MachineState(
        candidate=_fields(candidate, _CANDIDATE),
        event=_fields(event, _EVENT),
        hotspot=_fields(hotspot, _HOTSPOT),
        hotspot_linked=bool(hotspot and hotspot.candidate_id),
        window=window,
    )


def _evidence(db: Session, t: ReanalysisTarget) -> str:
    lower, upper = target_media_bounds(db, t)
    rows = db.exec(
        select(RawSegment, Transcript)
        .outerjoin(Transcript, Transcript.segment_id == RawSegment.id)
        .where(RawSegment.session_id == t.session_id, RawSegment.start_ts < upper, RawSegment.end_ts > lower)
        .order_by(RawSegment.seq, RawSegment.start_ts)
    ).all()
    media = session_maps(db, [t.session_id])[t.session_id]
    parts = [
        stable_id(
            seg.model_dump_json(include={"seq", "start_ts", "end_ts", "duration_s"}),
            canonical_hash(media_file_identity(seg)),
            tr.model_dump_json(exclude={"id", "segment_id"}) if tr else "",
        )
        for seg, tr in rows
    ]
    comments = db.exec(
        select(Danmaku)
        .where(Danmaku.session_id == t.session_id, Danmaku.ts >= lower, Danmaku.ts < upper)
        .order_by(Danmaku.ts, Danmaku.id)
    )
    parts.extend(stable_id(c.model_dump_json(exclude={"id", "session_id", "room_id"})) for c in comments)
    if t.kind == "hotspot":
        h = db.get_one(HotspotEvent, t.source_id)
        info = json.loads(h.evidence_json or "{}")
        for entry in info.get("items", []) if isinstance(info, dict) else []:
            detail = entry.get("detail") if isinstance(entry, dict) else None
            if isinstance(detail, dict) and type(detail.get("segment_id")) is int:
                detail["segment_id"] -= media.identity.offsets.get("raw_segments", 0)
        parts.extend(
            [
                canonical_hash(info),
                h.model_dump_json(
                    include={
                        "start_ts",
                        "end_ts",
                        "peak_ts",
                        "heat_score",
                        "evidence_coverage",
                        "representative_danmaku_json",
                        "transcript_text",
                    }
                ),
            ]
        )
    return stable_id(*parts)


def _prefix(sid: int, group: str = "") -> str:
    return f"{PREFIX}{sid}:" + (group + ":" if group else "")


def _latest(db: Session, sid: int, group: str) -> Edition | None:
    prefix = _prefix(sid, group)
    row = db.exec(
        select(AppSetting.value)
        .where(AppSetting.key.between(prefix, prefix + "~"))
        .order_by(AppSetting.key.desc())
        .limit(1)
    ).first()
    return Edition.model_validate_json(row) if row else None


def dormant_targets(db: Session, sid: int) -> dict[int, ReanalysisTarget]:
    """查找已恢复至未入选状态的热点，保留的历史候选不能另算作分段候选。"""
    prefix = _prefix(sid)
    rows = db.connection().exec_driver_sql(
        """SELECT s.value FROM app_settings s WHERE s.key BETWEEN ? AND ?
           AND json_extract(s.value,'$.target.kind')='hotspot'
           AND json_extract(s.value,'$.target.candidate_id') IS NOT NULL
           AND json_extract(s.value,'$.after.hotspot_linked')=0
           AND NOT EXISTS (SELECT 1 FROM app_settings n
                           WHERE n.key>s.key AND n.key<substr(s.key,1,length(s.key)-16)||'~')""",
        (prefix, prefix + "~"),
    )
    targets = {}
    for (raw,) in rows:
        saved = Edition.model_validate_json(raw)
        t = saved.target
        h = db.get(HotspotEvent, t.source_id)
        c = db.get(HighlightCandidate, t.candidate_id)
        if (
            h
            and h.session_id == sid
            and h.candidate_id is None
            and c
            and c.session_id == sid
            and c.created_at == saved.candidate_created
        ):
            targets[t.source_id] = t
    return targets


def restore_windows(db: Session, sid: int, group: str) -> list[MediaWindow]:
    """在开始恢复事务前定位本次需要核查的原片，避免持有写锁探测文件。"""
    last = _latest(db, sid, group)
    if last is None:
        return []
    lower, upper = target_media_bounds(db, last.target)
    return [MediaWindow(sid, lower, upper)]


def _review(state: MachineState) -> dict[str, JsonValue]:
    features = json.loads(
        (state.candidate or {}).get("features_json") or (state.hotspot or {}).get("features_json") or "{}"
    )
    return (state.window or {}).get("editorial_review") or features.get("editorial_review") or {}


def _frozen_inputs(state: MachineState) -> str | None:
    review = _review(state)
    initial = (review.get("provenance") or {}).get("initial_input")
    if initial is None or not review.get("revision"):
        return None
    return canonical_hash([initial, review.get("input"), review["revision"]])


def record(db: Session, t: ReanalysisTarget, before: MachineState, actor: str, restored: int | None = None) -> Edition:
    """在写入重评结果的同一事务中追加历史记录。"""
    media = session_maps(db, [t.session_id])[t.session_id]
    original = source_address(db, db.get_one(RawSegment, t.segment_id), initialize=True)
    origin = (
        media.key("hotspot_events", t.source_id)
        if t.kind == "hotspot"
        else media.key("raw_segments", t.segment_id, f"{datetime_epoch(t.peak_ts):.6f}")
    )
    group = stable_id(original.library or "", origin)
    last = _latest(db, t.session_id, group)
    candidate = db.get(HighlightCandidate, t.candidate_id) if t.candidate_id else None
    after = capture(db, t)
    fingerprint = _evidence(db, t)
    previous = last.evidence if last and last.after == before else None
    if previous is None and _frozen_inputs(before) is not None and _frozen_inputs(before) == _frozen_inputs(after):
        previous = fingerprint
    version = Edition(
        group=group,
        revision=last.revision + 1 if last else 1,
        target=t,
        source=original,
        before=before,
        after=after,
        evidence=fingerprint,
        before_evidence=previous,
        candidate_created=candidate.created_at if candidate else None,
        actor=actor,
        at=datetime.now(UTC),
        restored=restored,
    )
    db.add(AppSetting(key=f"{_prefix(t.session_id, group)}{version.revision:016d}", value=version.model_dump_json()))
    db.flush()
    return version


def _summary(state: MachineState) -> ComparedResult:
    c, h, w = state.candidate or {}, state.hotspot or {}, state.window or {}
    features = json.loads(c.get("features_json") or h.get("features_json") or "{}")
    review = w.get("editorial_review") or features.get("editorial_review") or {}
    result = (review.get("execution") or {}).get("result") or {}
    return ComparedResult(
        status=c.get("status"),
        score=c.get("highlight_score", h.get("clip_score")),
        reason=c.get("reason") or h.get("summary"),
        start=c.get("start_ts", w.get("start_ts")),
        end=c.get("end_ts", w.get("end_ts")),
        verdict=result.get("verdict"),
    )


def editions(db: Session, sid: int, offset: int, limit: int) -> list[EditionView]:
    """分页读取本场比较摘要，包括恢复操作本身。"""
    prefix = _prefix(sid)
    rows = db.connection().exec_driver_sql(
        """SELECT value,max(CAST(substr(key,-16) AS INTEGER)) OVER (PARTITION BY substr(key,1,length(key)-16))
           FROM app_settings WHERE key BETWEEN ? AND ?
           ORDER BY json_extract(value,'$.at') DESC,key DESC LIMIT ? OFFSET ?""",
        (prefix, prefix + "~", limit, offset),
    )
    result = []
    for raw, latest in rows:
        v = Edition.model_validate_json(raw)
        result.append(
            EditionView(
                group=v.group,
                revision=v.revision,
                latest=latest,
                before_verifiable=v.before_evidence is not None,
                actor=v.actor,
                at=v.at,
                segment=v.source.segment,
                peak=v.target.peak_ts,
                before=_summary(v.before),
                after=_summary(v.after),
                restored=v.restored,
            )
        )
    return result


def _apply(row: SQLModel, names: tuple[str, ...], values: dict[str, JsonValue]) -> None:
    if set(values) != set(names):
        raise ValueError("机器结果版本的字段不完整")
    for name in names:
        field = type(row).model_fields[name]
        setattr(row, name, TypeAdapter(field.annotation).validate_python(values[name]))


def restore(
    db: Session, sid: int, group: str, sequence: int, side: Literal["before", "after"], expected: int, actor: str
) -> Edition:
    """将选定历史版本重新用于同一素材，人工决定、原始媒体及旧版本继续保留。"""
    from app.analysis.editorial_reanalysis import _update_idle_tasks

    last = _latest(db, sid, group)
    saved = db.get(AppSetting, f"{_prefix(sid, group)}{sequence:016d}")
    if last is None or saved is None:
        raise KeyError(group)
    chosen = Edition.model_validate_json(saved.value)
    t = last.target
    if (
        last.revision != expected
        or t.session_id != sid
        or chosen.target.session_id != sid
        or chosen.group != last.group
        or last.group != group
    ):
        raise KnowledgeConflict("重评版本已更新，请重新比较")
    candidate = db.get(HighlightCandidate, t.candidate_id) if t.candidate_id else None
    event = db.get(HighlightEvent, t.event_id) if t.event_id else None
    hotspot = db.get(HotspotEvent, t.source_id) if t.kind == "hotspot" else None
    raw = db.get(RawSegment, t.segment_id)
    if (
        raw is None
        or raw.session_id != sid
        or (candidate and (candidate.session_id != sid or candidate.created_at != last.candidate_created))
        or (event is not None and (event.session_id != sid or event.candidate_id != t.candidate_id))
        or (t.kind == "hotspot" and (hotspot is None or hotspot.session_id != sid))
    ):
        raise KnowledgeConflict("原始素材或候选归属已变化")
    source = source_address(db, raw)
    if (source.library, source.session_key, source.segment) != (
        chosen.source.library,
        chosen.source.session_key,
        chosen.source.segment,
    ):
        raise KnowledgeConflict("本场素材的原始库或场次身份已变化")
    current = capture(db, t)
    expected_evidence = chosen.before_evidence if side == "before" else chosen.evidence
    lower, upper = target_media_bounds(db, t)
    if (
        current != last.after
        or not media_snapshot_is_current(db, sid, start=lower, end=upper)
        or expected_evidence != _evidence(db, t)
    ):
        raise KnowledgeConflict("当前机器结果或原片依据已变化")
    live = t
    if hotspot and hotspot.candidate_id is None:
        live = t.model_copy(update={"candidate_id": None, "event_id": None})
    protection = target_protection(db, live) or (event_protection_reason(db, event) if event else None)
    if protection:
        raise KnowledgeConflict(f"当前审核或下游任务受保护：{protection}")
    state = chosen.before if side == "before" else chosen.after
    if state.candidate is not None and (candidate is None or event is None or state.event is None):
        raise KnowledgeConflict("历史候选或审核事件缺失")
    if candidate is not None and event is not None:
        if state.candidate is None:
            candidate.status = CandidateStatus.REJECTED
            event.review_status, event.review_reason = ReviewStatus.REJECTED, "已恢复至尚未入选的版本"
        else:
            _apply(candidate, _CANDIDATE, state.candidate)
            _apply(event, _EVENT, state.event)
        event.updated_at = datetime.now(UTC)
        _update_idle_tasks(db, candidate, None)
    if hotspot is not None and state.hotspot is not None:
        _apply(hotspot, _HOTSPOT, state.hotspot)
        hotspot.candidate_id = t.candidate_id if state.hotspot_linked else None
        hotspot.updated_at = datetime.now(UTC)
    if t.kind == "segment":
        row, windows, index = _window(db, t)
        if index is not None:
            windows.pop(index)
        if state.window is not None:
            window = dict(state.window)
            window["candidate_id"] = t.candidate_id if window.pop("linked") else None
            windows.append(window)
        if row is not None or windows:
            row = row or AppSetting(key=f"editorial_segment:{t.segment_id}")
            row.value = json.dumps(
                {"schema_version": "segment-editorial-v1", "segment_id": t.segment_id, "windows": windows},
                ensure_ascii=False,
            )
            db.add(row)
    db.flush()
    return record(db, t, current, actor, restored=sequence)
