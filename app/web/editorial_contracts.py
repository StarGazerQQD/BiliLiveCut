# ruff: noqa: D100
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.analysis.editorial_contracts import (
    ContextDirection,
    EditorialEvidence,
    EditorialExecutionV1,
    FailureCode,
    ModelAttempt,
    TimeRange,
)
from app.analysis.model_outputs import OutputIssue
from app.analysis.reanalysis_targets import ReanalysisSelection, ReanalysisTarget
from app.analysis.summary_chapters import ChapterSummary
from app.recording.source_location import SourceLocation


class EditorialPresentation(BaseModel):
    """时间线与审片共用的已验证展示，不携带密钥、路径或原始模型响应。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal["editorial-view-v1"] = "editorial-view-v1"
    hotspot_event_id: int | None = None
    candidate_id: int | None = None
    event_id: int | None = None
    title: str
    summary: str
    explanation_state: Literal["available", "failed", "unverified", "not_run"]
    explanation_error: FailureCode | None = None
    explanation_operation_id: str | None = None
    editorial_operation_id: str | None = None
    editorial_state: Literal["succeeded", "failed", "disabled", "cancelled", "not_run", "invalid"] = "not_run"
    execution: EditorialExecutionV1 | None = None
    previous_attempts: list[ModelAttempt] = Field(default_factory=list, max_length=32)
    subsequent_attempts: list[ModelAttempt] = Field(default_factory=list, max_length=32)
    evidence: list[EditorialEvidence] = Field(default_factory=list)
    time_origin_epoch_s: float | None = None
    expanded_context: ContextDirection | None = None
    technical_score: float | None = None
    heat_score: float | None = None
    cutability: Literal["verified", "unavailable", "unknown"] = "unknown"
    clip_standalone: bool | None = None
    clip_boundary_status: Literal["complete", "uncertain"] = "uncertain"
    clip_bounds: TimeRange | None = None
    clip_bounds_error: str | None = None


class EditorialTimelinePoint(BaseModel):
    """为新增字段提供正式类型，同时保留已有时间线兼容字段。"""

    model_config = ConfigDict(extra="allow")
    key: str
    point_type: Literal["hotspot", "segment"]
    segment_id: int | None = None
    source_location: SourceLocation | None = None
    hotspot_event_id: int | None = None
    candidate_id: int | None = None
    event_id: int | None = None
    title: str
    summary: str
    offset_s: float
    duration_s: float
    hotspot_duration_s: float | None = None
    clip_duration_s: float | None = None
    rejected: bool
    editorial: EditorialPresentation


class SummaryVerificationPresentation(BaseModel):
    """正文与事实核验分别展示，失败草稿不会冒充正式结果。"""

    status: Literal["not_run", "pending", "verifying", "verified", "needs_review", "failed"] = "not_run"
    completed_nodes: int = Field(default=0, ge=0)
    total_nodes: int = Field(default=0, ge=0)
    error: str | None = None
    issues: list[OutputIssue] = Field(default_factory=list)


class SessionSummaryPresentation(BaseModel):
    """兼容既有总结字段，并正式披露草稿和核验进度。"""

    model_config = ConfigDict(extra="allow")
    status: Literal["recording", "waiting", "pending", "generating", "unconfigured", "failed", "ready", "archived"]
    analysis_basis: Literal["full_session_asr"] = "full_session_asr"
    transcript_count: int = Field(default=0, ge=0)
    character_count: int = Field(default=0, ge=0)
    summary: str | None = None
    source: Literal["llm", "empty"] | None = None
    generated_at: str | None = None
    needs_regeneration: bool = False
    coverage: dict[str, JsonValue] = Field(default_factory=dict)
    draft_summary: str | None = None
    draft_chapter: int | None = None
    chapters: list[ChapterSummary] = Field(default_factory=list)
    chapter_timeline: str | None = None
    draft_parsed: bool = True
    draft_generated_at: str | None = None
    verification: SummaryVerificationPresentation = Field(default_factory=SummaryVerificationPresentation)
    error: str | None = None


class EditorialTimelineResponse(BaseModel):
    """场次读取只投影持久状态，不能隐式发起模型请求。"""

    session: dict[str, JsonValue]
    timezone: str
    points: list[EditorialTimelinePoint]
    counts: dict[str, int]
    whole_session_summary: SessionSummaryPresentation | None = None


class EditorialPreview(BaseModel):
    """服务端生成的有限目标快照。"""

    session_id: int
    total: int
    targets: list[ReanalysisTarget]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    next_offset: int | None


class EditorialSubmission(BaseModel):
    """明确提交与预览完全一致的选择。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    selection: ReanalysisSelection
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class EditorialJobAccepted(BaseModel):
    """后续通过既有作业 HTTP 接口恢复进度和取消操作。"""

    job_id: str
    status: str
    status_url: str
