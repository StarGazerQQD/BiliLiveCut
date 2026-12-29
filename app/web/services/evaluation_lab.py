# ruff: noqa: D100
from __future__ import annotations

import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock
from typing import Annotated, Literal, Self
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlmodel import Session, select

from app.analysis import llm, llm_providers
from app.analysis.editorial_contracts import EditorialReviewInputV1, TimeRange
from app.analysis.editorial_evaluation import match_intervals
from app.analysis.editorial_evaluation_io import datetime_epoch, session_records
from app.analysis.editorial_provenance import canonical_hash
from app.analysis.editorial_review import judge_editorial, review_policy_identity
from app.analysis.editorial_samples import split_for
from app.analysis.event_rule_features import event_rule_features, normalized_score
from app.analysis.highlight import weighted_rule_score
from app.analysis.knowledge import MissingKnowledgeScope, scope_for
from app.analysis.scoring_config import ScoringOptions, get_scoring_config
from app.db.candidate_origin import is_chronicle_candidate, is_chronicle_event
from app.db.entities import (
    AppSetting,
    HighlightCandidate,
    HighlightEvent,
    HotspotEvent,
    RawSegment,
    RecordingSession,
    ReviewStatus,
)
from app.db.session import get_session

Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
_UNCONFIRMED = "请求中或结果未确认"
_ACTIVE: set[str] = set()
_ACTIVE_LOCK = Lock()


class Sample(BaseModel):
    """带人工标签的候选区间。"""

    key: str
    positive: bool
    truth: TimeRange
    bounds: TimeRange
    features: dict[str, float]
    evidence: str | None


class Benchmark(BaseModel):
    """冻结的场次样本和排除计数。"""

    samples: list[Sample]
    excluded: int


class BenchmarkInfo(BaseModel):
    """只向浏览器提供样本覆盖范围。"""

    id: Digest
    positive: int
    negative: int
    excluded: int
    replayable: int


class LabRoute(BaseModel):
    """由服务端核验的模型策略身份。"""

    id: Digest
    name: str


class LabState(BaseModel):
    """场次可用的评测基准与选项。"""

    versions: list[BenchmarkInfo]
    weights: dict[str, float]
    routes: list[LabRoute]


class LabRetry(BaseModel):
    """管理员对一条失败或中断记录的再次付费确认。"""

    model_config = ConfigDict(extra="forbid")
    sample_key: str = Field(min_length=1)
    receipt: Digest
    confirm_possible_charge: Literal[True]


class LabStep(BaseModel):
    """已明确授权发送证据的一次请求。"""

    model_config = ConfigDict(extra="forbid")
    version: Digest
    route: Digest
    confirm: Literal[True]
    retry: LabRetry | None = None


class StepResult(BaseModel):
    """本次评测的进度和失败原因。"""

    remaining: int
    error: str | None = None


class LabArm(BaseModel):
    """单组规则或模型配置。"""

    model_config = ConfigDict(extra="forbid")
    rules: ScoringOptions | None = None
    threshold: float = Field(default=0.5, ge=0, le=1)
    route: Digest | None = None

    @model_validator(mode="after")
    def exclusive(self) -> Self:
        """避免把规则分和模型推荐混为一种预测。"""
        if (self.rules is None) == (self.route is None):
            raise ValueError("请选择一条模型路由或一组规则权重")
        return self


class LabComparison(BaseModel):
    """固定基准下两组可比较的决策。"""

    version: Digest
    left: LabArm
    right: LabArm
    iou: float = Field(default=0.5, gt=0, le=1)


class CostPoint(BaseModel):
    """已报告的用量和估算费用，缺失时保持未知。"""

    tokens: int | None
    usd: float | None


class Prediction(CostPoint):
    """不含原文的独立判断。"""

    selected: bool | None
    attempt_id: str | None = None
    bounds: TimeRange | None = None
    error: str | None = None

    def receipt(self, key: str) -> str:
        """绑定场次、基准、路由、样本及本次结果，兼容没有请求编号的旧记录。"""
        return canonical_hash([key, self.model_dump(mode="json")])


class LabMetrics(BaseModel):
    """单组指标与累计用量。"""

    recall: float | None
    false_positive_rate: float | None
    matches: int
    false_positives: int
    missing: int
    unavailable: int
    unevaluated: int
    unconfirmed: int
    failed: int
    errors: dict[str, str]
    retryable: dict[str, Digest]
    curve: list[CostPoint]


class LabReport(BaseModel):
    """共用正负样本分母的双组报告。"""

    common: int
    positives: int
    negatives: int
    left: LabMetrics
    right: LabMetrics


def _prefix(db: Session, sid: int, *, create: bool = False) -> str:
    if not db.get(RecordingSession, sid):
        raise HTTPException(404, "场次不存在")
    if split_for(db, sid) == "holdout":
        raise HTTPException(409, "留出场次不参与调参和模型选择")
    try:
        identity = scope_for(db, "session", sid, "", initialize=create).key
    except MissingKnowledgeScope:
        if create:
            raise
        identity = "unregistered"
    return "editorial_lab:v1:" + identity + ":"


def _benchmark(db: Session, sid: int) -> Benchmark:
    session, records = session_records(db, sid)
    recording = db.get(RecordingSession, sid)
    if recording is None:
        raise HTTPException(404, "场次不存在")
    starts = db.exec(select(RawSegment.start_ts).where(RawSegment.session_id == sid)).all()
    origin = min([datetime_epoch(recording.started_at)] + [datetime_epoch(t) for t in starts if t])
    query = select(HighlightCandidate).where(HighlightCandidate.session_id == sid, ~is_chronicle_candidate())
    candidates = {c.id: c for c in db.exec(query)}
    hotspots = {f"hotspot:{h.id}": h for h in db.exec(select(HotspotEvent).where(HotspotEvent.session_id == sid))}
    events = {
        e.candidate_id: e
        for e in db.exec(select(HighlightEvent).where(HighlightEvent.session_id == sid, ~is_chronicle_event()))
    }
    samples: list[Sample] = []
    dimensions = ScoringOptions().weights
    seen: set[int] = set()
    for row in records:
        hotspot = hotspots.get(row.key)
        if hotspot is not None:
            cid = hotspot.candidate_id
        elif row.key.startswith("candidate:"):
            cid = int(row.key.split(":")[1])
        else:
            continue
        if cid is None or cid in seen or cid not in events or cid not in candidates:
            continue
        event = events[cid]
        positive = event.review_status in ReviewStatus.POSITIVE
        if (
            not event.review_by.strip()
            or event.review_by.strip().lower() == "auto"
            or (not positive and event.review_status not in {ReviewStatus.REJECTED, ReviewStatus.NOT_EXCITING})
        ):
            continue
        start = event.adjusted_start_ts or event.raw_start_ts
        end = event.adjusted_end_ts or event.raw_end_ts
        a = datetime_epoch(start) - origin if start else row.bounds.start_s
        b = datetime_epoch(end) - origin if end else row.bounds.end_s
        if not any(r.start_s <= a < b <= r.end_s for r in session.recording_ranges):
            continue
        candidate = candidates[cid]
        try:
            payload = json.loads(candidate.features_json or "{}")
        except json.JSONDecodeError as exc:
            raise HTTPException(409, f"候选 #{cid} 的评分记录损坏，请核对来源") from exc
        if not isinstance(payload, dict):
            raise HTTPException(409, f"候选 #{cid} 的评分记录格式无效")
        values = payload.get("features")
        signals = payload.get("signal_scores")
        if "features" not in payload and isinstance(signals, dict):
            values = event_rule_features(
                signals, hotspot.evidence_json if hotspot else None, candidate.start_ts, candidate.end_ts
            )
        features = {}
        if isinstance(values, dict):
            features = {k: v for k in dimensions if (v := normalized_score(values.get(k))) is not None}
        samples.append(
            Sample(
                key=row.key,
                positive=positive,
                truth=TimeRange(start_s=a, end_s=b),
                bounds=row.bounds,
                features=features,
                evidence=canonical_hash(row.input.model_dump(mode="json")) if row.input else None,
            )
        )
        seen.add(cid)
    if not samples:
        raise HTTPException(409, "本场没有可用的人工审核标签和连续录制区间")
    return Benchmark(
        samples=sorted(samples, key=lambda s: (s.bounds.start_s, s.key)), excluded=len(events) - len(samples)
    )


def _routes() -> dict[str, llm_providers.LLMProvider]:
    return {
        canonical_hash(review_policy_identity(providers=[p])): p for p in llm_providers.active_providers("analysis")
    }


def lab_state(sid: int, *, freeze: bool = False) -> LabState:
    """只保存审核标签、区间、维度和输入摘要。素材与正文不复制到样本库。"""
    with get_session() as db:
        if freeze:
            db.connection().exec_driver_sql("BEGIN")
            data = _benchmark(db, sid)
    versions: list[BenchmarkInfo] = []
    with get_session() as db:
        if freeze:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        prefix = _prefix(db, sid, create=freeze) + "set:"
        if freeze:
            key = prefix + canonical_hash(data.model_dump(mode="json"))
            if not db.get(AppSetting, key):
                db.add(AppSetting(key=key, value=data.model_dump_json()))
                db.flush()
        for entry in db.exec(
            select(AppSetting)
            .where(AppSetting.key.between(prefix, prefix + "~"))
            .order_by(AppSetting.updated_at.desc(), AppSetting.key)
        ):
            bench = Benchmark.model_validate_json(entry.value)
            positive = sum(s.positive for s in bench.samples)
            versions.append(
                BenchmarkInfo(
                    id=entry.key.removeprefix(prefix),
                    positive=positive,
                    negative=len(bench.samples) - positive,
                    excluded=bench.excluded,
                    replayable=sum(s.evidence is not None for s in bench.samples),
                )
            )
    return LabState(
        versions=versions,
        weights=get_scoring_config().weights,
        routes=[LabRoute(id=k, name=f"{p.name} · {p.model}") for k, p in _routes().items()],
    )


def _load(db: Session, sid: int, version: str) -> tuple[str, list[Sample]]:
    prefix = _prefix(db, sid)
    entry = db.get(AppSetting, prefix + "set:" + version)
    if not entry:
        raise HTTPException(404, "未找到本场基准集")
    bench = Benchmark.model_validate_json(entry.value)
    if canonical_hash(bench.model_dump(mode="json")) != version:
        raise HTTPException(409, "基准集校验失败")
    return prefix + "trial:" + version + ":", bench.samples


def _results(db: Session, prefix: str) -> dict[str, Prediction]:
    return {
        r.key.removeprefix(prefix): Prediction.model_validate_json(r.value)
        for r in db.exec(select(AppSetting).where(AppSetting.key.between(prefix, prefix + "~")))
    }


@contextmanager
def _active_trial(key: str) -> Iterator[None]:
    # 同库只有一个 Web 服务进程。只保护集合操作，不在调用模型时占用锁。
    with _ACTIVE_LOCK:
        if key in _ACTIVE:
            raise HTTPException(409, "该样本仍在评测中，请稍后重新比较")
        _ACTIVE.add(key)
    try:
        yield
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.remove(key)


def _claim(key: str, placeholder: str, retry: LabRetry | None) -> Prediction | None:
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        row = db.get(AppSetting, key)
        if retry is None:
            if row is not None:
                raise HTTPException(409, "样本已领取，请刷新评测结果")
            db.add(AppSetting(key=key, value=placeholder))
            return None
        if row is None:
            raise HTTPException(409, "无法找到重试记录，请重新比较")
        previous = Prediction.model_validate_json(row.value)
        if previous.selected is not None or previous.receipt(key) != retry.receipt:
            raise HTTPException(409, "重试记录已变化，请重新比较")
        row.value = placeholder
        return previous


def run_step(sid: int, step: LabStep) -> StepResult:
    """领取未评测样本，或仅重试管理员明确确认的那一次失败。"""
    provider = _routes().get(step.route)
    if provider is None:
        raise HTTPException(409, "模型路由或策略已变更，请刷新")
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        base, samples = _load(db, sid, step.version)
        prefix = base + step.route + ":"
        done = _results(db, prefix)
        pending = [s for s in samples if s.evidence and s.key not in done]
        if retry := step.retry:
            item = next((s for s in samples if s.key == retry.sample_key and s.evidence), None)
            if not item:
                raise HTTPException(409, "样本或证据不可用，请重新比较")
        else:
            if not pending:
                return StepResult(remaining=0)
            item = pending[0]
        _, records = session_records(db, sid)
        source = next((r.input for r in records if r.key == item.key), None)
        if source is None or canonical_hash(source.model_dump(mode="json")) != item.evidence:
            raise HTTPException(409, "本场证据已变更，无法重放旧输入，请重新冻结")
    key = prefix + item.key
    with _active_trial(key):
        attempt_id = uuid4().hex
        placeholder = Prediction(
            tokens=None, usd=None, selected=None, attempt_id=attempt_id, error=_UNCONFIRMED
        ).model_dump_json()
        previous = _claim(key, placeholder, step.retry)
        prediction = _evaluate(key, source, step.version, item.bounds, provider)
        prediction.attempt_id = attempt_id
        if previous:
            # 任一次请求用量未知时，累计用量也保持未知。
            prediction.tokens = (
                previous.tokens + prediction.tokens
                if previous.tokens is not None and prediction.tokens is not None
                else None
            )
            prediction.usd = (
                previous.usd + prediction.usd if previous.usd is not None and prediction.usd is not None else None
            )
        with get_session() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = db.get(AppSetting, key)
            if row is None or row.value != placeholder:
                raise HTTPException(409, "样本记录已变化，请重新比较")
            row.value = prediction.model_dump_json()
    return StepResult(remaining=len(pending) if retry else len(pending) - 1, error=prediction.error)


def _evaluate(
    key: str,
    source: EditorialReviewInputV1,
    version: str,
    original: TimeRange,
    provider: llm_providers.LLMProvider,
) -> Prediction:
    execution = judge_editorial(
        lambda direction: source if direction is None else None,
        revision=version,
        budget=llm.new_editorial_budget(target="evaluation:" + canonical_hash(key)),
        experiment=provider,
    ).execution
    usage = [a.usage for a in execution.attempts]
    result = execution.result
    bounds = result.suggested_bounds if result else None
    tokens = [
        u.input_tokens + u.output_tokens for u in usage if u.input_tokens is not None and u.output_tokens is not None
    ]
    costs = [u.estimated_cost_usd for u in usage if u.estimated_cost_usd is not None]
    return Prediction(
        tokens=sum(tokens) if usage and len(tokens) == len(usage) else None,
        usd=math.fsum(costs) if usage and len(costs) == len(usage) else None,
        selected=result.verdict == "recommend" if result else None,
        error=execution.error,
        bounds=TimeRange(start_s=bounds.start_s, end_s=bounds.end_s) if bounds else original,
    )


def _predict(db: Session, prefix: str, samples: list[Sample], arm: LabArm) -> dict[str, Prediction]:
    if arm.route:
        return _results(db, prefix + arm.route + ":")
    if arm.rules is None:
        raise ValueError("缺少评分权重")
    weights = arm.rules.weights
    return {
        s.key: Prediction(selected=weighted_rule_score(s.features, weights) >= arm.threshold, tokens=0, usd=0)
        for s in samples
        if any(weights[k] > 0 for k in s.features)
    }


def compare(sid: int, request: LabComparison) -> LabReport:
    """在相同可判定样本上匹配，费用曲线计入本组失败调用。"""
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        prefix, samples = _load(db, sid, request.version)
        left, right = (_predict(db, prefix, samples, arm) for arm in (request.left, request.right))
        with _ACTIVE_LOCK:
            active = _ACTIVE.copy()
    common = [s for s in samples if all(s.key in arm and arm[s.key].selected is not None for arm in (left, right))]
    truth = [s.truth for s in common if s.positive]
    negatives = len(common) - len(truth)

    def metrics(arm: dict[str, Prediction], spec: LabArm) -> LabMetrics:
        selected = [s for s in common if arm[s.key].selected]
        matches = len(
            match_intervals([arm[s.key].bounds or s.bounds for s in selected if s.positive], truth, request.iou)
        )
        false = sum(not s.positive for s in selected)
        curve: list[CostPoint] = []
        tokens: int | None = 0
        usd: float | None = 0
        unavailable = unevaluated = unconfirmed = failed = 0
        retryable: dict[str, str] = {}
        for s in samples:
            value = arm.get(s.key)
            if value is None:
                if spec.route and s.evidence:
                    unevaluated += 1
                else:
                    unavailable += 1
                continue
            if value.selected is None:
                if spec.route and s.evidence:
                    key = prefix + spec.route + ":" + s.key
                    if key not in active:
                        retryable[s.key] = value.receipt(key)
                if value.error == _UNCONFIRMED:
                    unconfirmed += 1
                else:
                    failed += 1
            tokens = tokens + value.tokens if tokens is not None and value.tokens is not None else None
            usd = usd + value.usd if usd is not None and value.usd is not None else None
            curve.append(CostPoint(tokens=tokens, usd=usd))
        return LabMetrics(
            matches=matches,
            recall=matches / len(truth) if truth else None,
            false_positives=false,
            false_positive_rate=false / negatives if negatives else None,
            missing=unavailable + unevaluated + unconfirmed + failed,
            unavailable=unavailable,
            unevaluated=unevaluated,
            unconfirmed=unconfirmed,
            failed=failed,
            errors={k: v.error or "未取得判断" for k, v in arm.items() if v.error or v.selected is None},
            retryable=retryable,
            curve=curve,
        )

    return LabReport(
        common=len(common),
        positives=len(truth),
        negatives=negatives,
        left=metrics(left, request.left),
        right=metrics(right, request.right),
    )
