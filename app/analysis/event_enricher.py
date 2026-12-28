# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from loguru import logger
from sqlmodel import Session

from app.analysis import llm, llm_providers
from app.analysis.editorial_contracts import (
    CONTEXT_SECONDS,
    EVIDENCE_MAX_CHARS,
    EXCERPT_MAX_CHARS,
    EXPANDED_CONTEXT_SECONDS,
    ContextDirection,
    EditorialReviewInputV1,
    FailureCode,
    ModelAttempt,
)
from app.analysis.editorial_evidence import EVIDENCE_POLICY_VERSION, EvidenceContextUnavailable, build_event_input
from app.analysis.editorial_explanation import EXPLANATION_POLICY_VERSION, EXPLANATION_PROMPT, GROUNDING_PROMPT, explain
from app.analysis.hotspot_lifecycle import resolve_merged_hotspot_event
from app.analysis.model_execution import ModelCallBudget
from app.analysis.timeline import datetime_epoch
from app.core.config import settings
from app.core.runtime_settings import configured_task
from app.db.entities import HotspotEvent, HotspotStatus, utcnow
from app.db.session import get_session
from app.models.authorization_revision import authorization_revisions

EVENT_ENRICHER_VERSION = 2
_RETRY_LIMIT = 3
_RETRY_DELAY_S = 300
_CATEGORIES = {"announcement", "audio_event", "discussion", "gameplay", "other", "performance", "reaction"}


class EventTargetUnavailableError(ValueError):
    """事件已删除、撤销或退出当前待评分状态。"""


class EventEvidenceChangedError(ValueError):
    """计算期间证据快照变化，必须重新计算而不能提交旧结果。"""


@dataclass(frozen=True, slots=True)
class EventEnricherConfig:
    """事件解释的集中输入与输出边界。"""

    context_s: float = CONTEXT_SECONDS
    max_evidence_chars: int = EVIDENCE_MAX_CHARS
    max_excerpt_chars: int = EXCERPT_MAX_CHARS
    max_entities: int = 12
    max_title_chars: int = 32
    max_summary_chars: int = 360

    def __post_init__(self) -> None:
        """拒绝无界或非有限的上下文和输出配置。"""
        if isinstance(self.context_s, bool) or not math.isfinite(self.context_s) or not 0 <= self.context_s <= 900:
            raise ValueError("context_s 必须在 0~900 秒之间")
        bounds = {
            "max_evidence_chars": (1000, EVIDENCE_MAX_CHARS),
            "max_excerpt_chars": (100, EXCERPT_MAX_CHARS),
            "max_entities": (1, 50),
            "max_title_chars": (12, 64),
            "max_summary_chars": (60, 1000),
        }
        for name, (lower, upper) in bounds.items():
            value = getattr(self, name)
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(f"{name} 必须在 {lower}~{upper} 之间")
        if self.max_excerpt_chars > self.max_evidence_chars:
            raise ValueError("单条证据上限不能超过总证据上限")


@dataclass(frozen=True, slots=True)
class EventEvidence:
    """兼容现有成片评分读取，同时保留明确的证据时间与精度。"""

    evidence_id: str
    evidence_type: str
    state: str
    score: float | None
    excerpts: tuple[str, ...]
    detail: Mapping[str, object]
    start_s: float | None
    end_s: float | None
    timing_precision: str
    context_role: str

    def to_prompt_payload(self) -> dict[str, object]:
        """转换为不携带路径或异常正文的证据载荷。"""
        return {
            "evidence_id": self.evidence_id,
            "type": self.evidence_type,
            "state": self.state,
            "excerpts": list(self.excerpts),
            "detail": dict(self.detail),
            "start_s": self.start_s,
            "end_s": self.end_s,
            "timing_precision": self.timing_precision,
            "context_role": self.context_role,
        }


@dataclass(frozen=True, slots=True)
class EventEvidenceBundle:
    """由实际内容与语义策略寻址的事件证据快照。"""

    event_id: int
    event_key: str
    session_id: int
    start_ts: str
    peak_ts: str
    end_ts: str
    heat_score: float
    detector_semantic_confidence: float
    evidence_coverage: float
    evidence: tuple[EventEvidence, ...]
    fingerprint: str
    source: EditorialReviewInputV1 | None

    @property
    def evidence_ids(self) -> frozenset[str]:
        """返回本快照允许引用的证据身份。"""
        return frozenset(item.evidence_id for item in self.evidence)

    def to_prompt_payload(self) -> dict[str, object]:
        """只输出经过完整范围和字节限制验证的模型输入。"""
        return (
            self.source.model_dump(mode="json", exclude={"cloud_source_sha256"})
            if self.source is not None
            else {"error": "context_unavailable"}
        )


@dataclass(frozen=True, slots=True)
class EventEnrichmentDraft:
    """事务外生成、事务内重新检查证据与策略后提交的解释。"""

    event_id: int
    bundle_fingerprint: str
    title: str
    summary: str
    category: str
    entities: tuple[str, ...]
    semantic_confidence: float
    evidence_ids: tuple[str, ...]
    source: str
    warnings: tuple[str, ...] = ()
    error: FailureCode | None = None
    attempts: tuple[ModelAttempt, ...] = ()
    elapsed_s: float = 0.0
    lexical_coverage: float | None = None
    authorization_identity: tuple[tuple[str, int], ...] = ()
    evidence_source_fingerprint: str | None = None
    expanded_context: ContextDirection | None = None
    operation_id: str | None = None


def evidence_source_fingerprint(source: EditorialReviewInputV1 | None) -> str | None:
    """绑定解释实际阅读的完整材料，基础事件身份保持独立。"""
    if source is None:
        return None
    return hashlib.sha256(
        json.dumps(source.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def event_evidence_source(
    db: Session,
    event: HotspotEvent,
    direction: ContextDirection | None = None,
    *,
    config: EventEnricherConfig | None = None,
) -> EditorialReviewInputV1 | None:
    """解释和判断共用方向明确的真实材料窗口。"""
    cfg = config or EventEnricherConfig()
    try:
        return build_event_input(
            db,
            event,
            context_s=EXPANDED_CONTEXT_SECONDS if direction is not None else cfg.context_s,
            max_evidence_chars=cfg.max_evidence_chars,
            max_excerpt_chars=cfg.max_excerpt_chars,
            context_direction=direction,
        )
    except EvidenceContextUnavailable:
        return None


def enrichment_matches_source(
    event: HotspotEvent, draft: EventEnrichmentDraft | None, source: EditorialReviewInputV1 | None
) -> bool:
    """缓存命中没有新草稿时，同样检查已保存解释的实际材料。"""
    metadata = _mapping(event.features_json).get("event_enrichment")
    actual = (
        draft.evidence_source_fingerprint
        if draft is not None
        else (metadata.get("evidence_source_fingerprint") if isinstance(metadata, Mapping) else None)
    )
    return actual == evidence_source_fingerprint(source)


def enrichment_source_is_current(
    db: Session,
    event: HotspotEvent,
    draft: EventEnrichmentDraft | None = None,
    *,
    config: EventEnricherConfig | None = None,
) -> bool:
    """提交及评分前核对扩展材料，避免基础窗口外变化命中过期解释。"""
    metadata = _mapping(event.features_json).get("event_enrichment")
    if draft is None and not isinstance(metadata, Mapping):
        return True
    direction = draft.expanded_context if draft is not None else metadata.get("expanded_context")
    if direction is not None and (not isinstance(direction, str) or direction not in {"before", "after", "both"}):
        return False
    if draft is not None and draft.evidence_source_fingerprint is None and direction is None:
        return True
    if draft is None and metadata.get("evidence_source_fingerprint") is None and direction is None:
        return True
    return enrichment_matches_source(event, draft, event_evidence_source(db, event, direction, config=config))


def _mapping(raw: str | None) -> dict[str, object]:
    value = json.loads(raw or "{}")
    if not isinstance(value, dict):
        raise ValueError("事件元数据必须是 JSON 对象")
    return value


def _detector_confidence(event: HotspotEvent) -> float:
    previous = _mapping(event.features_json).get("event_enrichment")
    value = previous.get("detector_semantic_confidence") if isinstance(previous, Mapping) else None
    if type(value) not in {int, float} or not math.isfinite(value):
        value = event.semantic_confidence
    return max(0.0, min(1.0, float(value)))


def build_event_evidence_bundle(
    db: Session,
    event_id: int,
    *,
    config: EventEnricherConfig | None = None,
    providers: list[llm_providers.LLMProvider] | None = None,
) -> EventEvidenceBundle:
    """读取主事件、连续录制上下文与当前策略，生成不含凭据的缓存身份。"""
    cfg = config or EventEnricherConfig()
    raw = db.get(HotspotEvent, event_id)
    if raw is None:
        raise EventTargetUnavailableError(f"HotspotEvent 不存在: event_id={event_id}")
    event = resolve_merged_hotspot_event(db, raw)
    if event.id is None or event.status == HotspotStatus.DISMISSED:
        raise EventTargetUnavailableError(f"事件不可用于解释: event_id={event_id}")
    source = event_evidence_source(db, event, config=cfg)
    evidence = (
        tuple(
            EventEvidence(
                evidence_id=item.evidence_id,
                evidence_type=item.type,
                state=item.state,
                score=item.detail.metrics.get("score"),
                excerpts=tuple(item.excerpts),
                detail=item.detail.model_dump(mode="json"),
                start_s=item.start_s,
                end_s=item.end_s,
                timing_precision=item.timing_precision,
                context_role=item.context_role,
            )
            for item in source.evidence
        )
        if source is not None
        else ()
    )
    routes = [
        {
            "id": item.id,
            "connection_id": item.connection_id,
            "model": item.model,
            "endpoint_sha256": hashlib.sha256(item.base_url.encode()).hexdigest(),
            "priority": item.priority,
            **({"deepseek_search_enabled": True} if item.deepseek_search_enabled else {}),
            **(
                {"supports_image_input": True}
                if settings.editorial_cloud_frames_enabled and item.supports_image_input
                else {}
            ),
        }
        for item in (llm_providers.active_providers("analysis") if providers is None else providers)
    ]
    snapshot = {
        "version": EVENT_ENRICHER_VERSION,
        "event_id": event.id,
        "event_key": event.event_key,
        "start": event.start_ts.isoformat(),
        "peak": event.peak_ts.isoformat(),
        "end": event.end_ts.isoformat(),
        "input": source.model_dump(mode="json") if source is not None else None,
        "policy": [EVIDENCE_POLICY_VERSION, EXPLANATION_POLICY_VERSION],
        "prompts": hashlib.sha256((EXPLANATION_PROMPT + GROUNDING_PROMPT).encode()).hexdigest(),
        "config": asdict(cfg),
        **(
            {
                "cloud_evidence": {
                    "frames": settings.editorial_cloud_frames_enabled,
                    **(
                        {"storyboard": True}
                        if settings.editorial_cloud_frames_enabled and settings.editorial_cloud_storyboard
                        else {}
                    ),
                    "knowledge": settings.editorial_cloud_knowledge_enabled,
                }
            }
            if settings.editorial_cloud_frames_enabled or settings.editorial_cloud_knowledge_enabled
            else {}
        ),
        "routes": routes,
        "evidence_coverage": event.evidence_coverage,
        "detector_semantic_confidence": _detector_confidence(event),
    }
    fingerprint = hashlib.sha256(
        json.dumps(snapshot, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return EventEvidenceBundle(
        event_id=event.id,
        event_key=event.event_key,
        session_id=event.session_id,
        start_ts=event.start_ts.isoformat(),
        peak_ts=event.peak_ts.isoformat(),
        end_ts=event.end_ts.isoformat(),
        heat_score=event.heat_score,
        detector_semantic_confidence=_detector_confidence(event),
        evidence_coverage=event.evidence_coverage,
        evidence=evidence,
        fingerprint=fingerprint,
        source=source,
    )


def _same_authorization(metadata: Mapping[str, object], identity: tuple[tuple[str, int], ...]) -> bool:
    stored = metadata.get("authorization_identity")
    return stored == dict(identity) if stored is not None else all(revision == 0 for _, revision in identity)


def _has_matching_success(event: HotspotEvent, fingerprint: str, source_fingerprint: str | None) -> bool:
    metadata = _mapping(event.features_json).get("event_enrichment")
    return bool(
        source_fingerprint
        and isinstance(metadata, Mapping)
        and metadata.get("version") == EVENT_ENRICHER_VERSION
        and metadata.get("policy_version") == EXPLANATION_POLICY_VERSION
        and metadata.get("status") == "succeeded"
        and metadata.get("bundle_fingerprint") == fingerprint
        and metadata.get("evidence_source_fingerprint") == source_fingerprint
        and event.title
        and event.summary
        and event.category
    )


def _enrichment_is_current(
    event: HotspotEvent,
    fingerprint: str,
    identity: tuple[tuple[str, int], ...] = (),
) -> bool:
    metadata = _mapping(event.features_json).get("event_enrichment")
    if (
        not isinstance(metadata, Mapping)
        or metadata.get("version") != EVENT_ENRICHER_VERSION
        or metadata.get("bundle_fingerprint") != fingerprint
    ):
        return False
    if metadata.get("status") == "succeeded":
        return bool(event.title and event.summary and event.category)
    if metadata.get("error") == "unauthorized":
        return _same_authorization(metadata, identity)
    if metadata.get("error") in {"disabled", "cancelled"}:
        return True
    failures = metadata.get("failure_count")
    if type(failures) is int and failures >= _RETRY_LIMIT:
        return True
    next_retry = metadata.get("next_retry_at")
    if not isinstance(next_retry, str):
        return False
    return datetime_epoch(utcnow()) < datetime_epoch(datetime.fromisoformat(next_retry))


def _confidence(source: EditorialReviewInputV1, coverage: float, references: Sequence[str]) -> float:
    referenced = [item for item in source.evidence if item.evidence_id in references and item.excerpts]
    semantic = [item for item in referenced if item.type in {"asr", "context_asr", "trend", "visual"}]
    ceiling = 0.95 if any(item.state == "available" for item in semantic) else 0.45 if semantic else 0.4
    return min(ceiling, 0.25 + max(0.0, min(1.0, coverage)) * 0.75)


@configured_task
def compute_event_enrichment(
    event_id: int,
    *,
    force: bool = False,
    config: EventEnricherConfig | None = None,
    budget: ModelCallBudget | None = None,
    evidence_source: EditorialReviewInputV1 | None = None,
    expanded_context: ContextDirection | None = None,
) -> EventEnrichmentDraft | None:
    """在事务外生成与核验解释，缓存成功和有限失败重试分别处理。"""
    cfg = config or EventEnricherConfig()
    budget = budget or llm.new_editorial_budget(target=f"hotspot:{event_id}")
    providers = llm_providers.active_providers("analysis")
    identity = tuple(
        sorted(
            {
                (provider.connection_id or f"legacy-{provider.id}", provider.authorization_revision)
                for provider in providers
            }
        )
    )
    with get_session() as db:
        bundle = build_event_evidence_bundle(db, event_id, config=cfg, providers=providers)
        event = db.get(HotspotEvent, bundle.event_id)
        if event is None:
            raise EventTargetUnavailableError("事件在读取时消失")
        actual_source = event_evidence_source(db, event, expanded_context, config=cfg)
        if evidence_source is not None and evidence_source != actual_source:
            raise EventEvidenceChangedError("解释实际上下文已变化，未采用旧判断材料")
        if (
            not force
            and _enrichment_is_current(event, bundle.fingerprint, identity)
            and (
                (
                    evidence_source is None
                    and expanded_context is None
                    or enrichment_matches_source(event, None, actual_source)
                )
                and enrichment_source_is_current(db, event, config=cfg)
            )
        ):
            return None
    if actual_source is None or not any(
        item.excerpts for item in actual_source.evidence if item.state in {"available", "degraded"}
    ):
        error: FailureCode = "context_unavailable"
        coverage = None
    else:
        result = explain(
            actual_source,
            budget,
            max_tokens=settings.hotspot_enrichment_llm_max_tokens,
            max_title_chars=cfg.max_title_chars,
            max_summary_chars=cfg.max_summary_chars,
            max_entities=cfg.max_entities,
        )
        if result.output is not None:
            value = result.output
            return EventEnrichmentDraft(
                event_id=bundle.event_id,
                bundle_fingerprint=bundle.fingerprint,
                title=value.title,
                summary=value.summary,
                category=value.category,
                entities=tuple(value.entities),
                semantic_confidence=round(
                    min(
                        value.semantic_confidence,
                        _confidence(actual_source, bundle.evidence_coverage, value.evidence_ids),
                    ),
                    6,
                ),
                evidence_ids=tuple(value.evidence_ids),
                source="llm",
                operation_id=budget.operation_id,
                attempts=budget.attempts,
                elapsed_s=budget.elapsed_s,
                lexical_coverage=result.lexical_coverage,
                authorization_identity=identity,
                evidence_source_fingerprint=evidence_source_fingerprint(actual_source),
                expanded_context=expanded_context,
            )
        assert result.error is not None
        error, coverage = result.error, result.lexical_coverage
    with get_session() as db:
        current = db.get(HotspotEvent, event_id)
        if (
            current is not None
            and _has_matching_success(
                current,
                bundle.fingerprint,
                evidence_source_fingerprint(actual_source),
            )
            and build_event_evidence_bundle(db, event_id, config=cfg).fingerprint == bundle.fingerprint
            and (
                enrichment_matches_source(
                    current, None, event_evidence_source(db, current, expanded_context, config=cfg)
                )
            )
        ):
            logger.warning("event_enrichment_retry_failed event={} error={} retained_success=true", event_id, error)
            return None
    description = (
        "自动解释未启用，尚无经过核验的内容摘要。" if error == "disabled" else "解释未完成核验，尚无可采用的内容摘要。"
    )
    return EventEnrichmentDraft(
        event_id=bundle.event_id,
        bundle_fingerprint=bundle.fingerprint,
        title="事件内容待复核",
        summary=description + "请查看原始证据并人工复核。",
        category="other",
        entities=(),
        semantic_confidence=0.0,
        evidence_ids=(),
        source="fallback",
        operation_id=budget.operation_id,
        warnings=(error,),
        error=error,
        attempts=budget.attempts,
        elapsed_s=budget.elapsed_s,
        lexical_coverage=coverage,
        authorization_identity=identity,
        evidence_source_fingerprint=evidence_source_fingerprint(actual_source),
        expanded_context=expanded_context,
    )


def commit_event_enrichment(
    db: Session, draft: EventEnrichmentDraft, *, config: EventEnricherConfig | None = None
) -> bool:
    """在写事务中检查最新身份并保存真实执行状态，不改热度及人工状态。"""
    if draft.error == "cancelled":
        return False
    cfg = config or EventEnricherConfig()
    try:
        current = build_event_evidence_bundle(db, draft.event_id, config=cfg)
    except EventTargetUnavailableError:
        return False
    current_event = db.get(HotspotEvent, draft.event_id)
    if (
        current_event is None
        or current.fingerprint != draft.bundle_fingerprint
        or not enrichment_source_is_current(db, current_event, draft, config=cfg)
    ):
        logger.info("event_enrichment_stale: event_id={}", draft.event_id)
        return False
    if draft.source not in {"llm", "fallback"} or (draft.source == "llm") != (draft.error is None):
        raise ValueError("解释来源和执行状态不一致")
    if (
        draft.category not in _CATEGORIES
        or not draft.title.strip()
        or len(draft.title) > cfg.max_title_chars
        or not draft.summary.strip()
        or len(draft.summary) > cfg.max_summary_chars
    ):
        raise ValueError("解释正文或类别无效")
    if not math.isfinite(draft.semantic_confidence) or not 0 <= draft.semantic_confidence <= 1:
        raise ValueError("解释置信度无效")
    actual_source = event_evidence_source(db, current_event, draft.expanded_context, config=cfg)
    actual_ids = {item.evidence_id for item in actual_source.evidence} if actual_source is not None else set()
    if not set(draft.evidence_ids).issubset(actual_ids):
        raise ValueError("解释引用不在当前证据中")
    event = db.get(HotspotEvent, current.event_id)
    if event is None:
        return False
    features = _mapping(event.features_json)
    previous = features.get("event_enrichment")
    if draft.error is not None and _has_matching_success(
        event,
        current.fingerprint,
        draft.evidence_source_fingerprint,
    ):
        logger.warning("event_enrichment_retry_failed event={} error={} retained_success=true", event.id, draft.error)
        return False
    if draft.error == "unauthorized":
        revisions = authorization_revisions(db)
        if any(revisions.get(identity, 0) != revision for identity, revision in draft.authorization_identity):
            return False
        if (
            isinstance(previous, Mapping)
            and previous.get("bundle_fingerprint") == current.fingerprint
            and previous.get("status") == "succeeded"
        ):
            return False
    failures = (
        previous.get("failure_count", 0)
        if isinstance(previous, Mapping)
        and previous.get("bundle_fingerprint") == current.fingerprint
        and (previous.get("error") != "unauthorized" or _same_authorization(previous, draft.authorization_identity))
        else 0
    )
    failures = failures if type(failures) is int and failures >= 0 else 0
    features["event_enrichment"] = {
        "version": EVENT_ENRICHER_VERSION,
        "policy_version": EXPLANATION_POLICY_VERSION,
        "bundle_fingerprint": current.fingerprint,
        "evidence_source_fingerprint": draft.evidence_source_fingerprint,
        "expanded_context": draft.expanded_context,
        "authorization_identity": dict(draft.authorization_identity),
        "source": draft.source,
        "operation_id": draft.operation_id,
        "status": "succeeded"
        if draft.error is None
        else draft.error
        if draft.error in {"disabled", "cancelled"}
        else "failed",
        "error": draft.error,
        "entities": list(draft.entities),
        "evidence_ids": list(draft.evidence_ids),
        "warnings": list(draft.warnings),
        "detector_semantic_confidence": current.detector_semantic_confidence,
        "attempts": [item.model_dump(mode="json") for item in draft.attempts],
        "elapsed_s": draft.elapsed_s,
        "lexical_coverage": draft.lexical_coverage,
        "enriched_at": utcnow().isoformat(),
        "failure_count": failures + 1 if draft.error is not None else 0,
        "next_retry_at": (utcnow() + timedelta(seconds=_RETRY_DELAY_S)).isoformat()
        if draft.error is not None
        else None,
    }
    event.title, event.summary, event.category = draft.title, draft.summary, draft.category
    event.semantic_confidence = draft.semantic_confidence
    event.features_json = json.dumps(features, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    event.updated_at = utcnow()
    db.add(event)
    logger.info("event_enrichment_committed: event_id={} source={} error={}", event.id, draft.source, draft.error)
    return True


@configured_task
def enrich_hotspot_event(
    event_id: int, *, force: bool = False, config: EventEnricherConfig | None = None
) -> EventEnrichmentDraft | None:
    """同步解释入口，同一预算覆盖生成和事实核验，写入前再次验证快照。"""
    draft = compute_event_enrichment(
        event_id, force=force, config=config, budget=llm.new_editorial_budget(target=f"hotspot:{event_id}")
    )
    if draft is None:
        return None
    with get_session() as db:
        connection = db.connection()
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        committed = commit_event_enrichment(db, draft, config=config)
    return draft if committed else None
