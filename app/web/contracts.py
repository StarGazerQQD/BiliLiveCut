"""Web API 核心读写路由的 Pydantic 响应契约模型。

所有公开读写路由通过 ``response_model`` 绑定明确字段结构，消除 ``openapi.json`` 中的泛化 ``object``，
同时通过 ``extra="allow"`` 兼容插件、来源扩展及历史动态附加字段。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.jobs.contracts import JobStatus
from app.recording.source_location import SourceLocation
from app.web.editorial_contracts import EditorialPresentation

TimestampValue = str | datetime | None


class ApiContractModel(BaseModel):
    """允许附加扩展字段的基础响应契约，兼顾 OpenAPI 强类型导出与动态字段兼容。"""

    model_config = ConfigDict(extra="allow")


# ── 通用状态与后台作业契约 ───────────────────────────────────────────────


class StatusResponse(ApiContractModel):
    """标准状态确认响应。"""

    status: str


class WebJobItem(ApiContractModel):
    """持久化后台作业视图（与 ``app.jobs.contracts.JobData`` 一致）。"""

    version: int = 1
    id: str
    type: str = ""
    label: str = ""
    owner: str = ""
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    dedup_key: str | None = None
    cancellable_while_running: bool = True
    status: JobStatus
    progress: int = Field(default=0, ge=0, le=100)
    message: str = ""
    result: dict[str, JsonValue] | None = None
    error: str | None = None
    attempt: int = 1
    created_at: str = ""
    updated_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    recovered: bool = False


class WebJobListResponse(ApiContractModel):
    """后台作业列表及当前访问者身份。"""

    jobs: list[WebJobItem]
    actor: str
    role: str


class JobAcceptedResponse(ApiContractModel):
    """提交后台作业后的受理响应。"""

    status: str = "accepted"
    job: WebJobItem


class JobOnlyResponse(ApiContractModel):
    """仅包装单条后台作业的受理响应（如媒体库重建）。"""

    job: WebJobItem


# ── 仪表盘、房间与录制预约契约 ───────────────────────────────────────────


class LiveSourceDescriptorView(ApiContractModel):
    """已注册直播来源描述。"""

    platform: str
    display_name: str = ""
    domains: list[str] = Field(default_factory=list)


class DashboardCountsView(ApiContractModel):
    """仪表盘核心实体计数。"""

    candidates: int
    clips: int
    active_sessions: int


class DashboardRoomView(ApiContractModel):
    """仪表盘与直播间列表中的房间完整运行态。"""

    id: int | None = None
    room_id: int | None = None
    platform: str = "bilibili"
    source_id: str | None = None
    input_url: str = ""
    title: str | None = None
    uploader_name: str | None = None
    highlight_threshold: float = 0.0
    auto_publish_threshold: float = 0.0
    auto_record: bool = False
    auto_analyze: bool = True
    auto_render: bool = False
    auto_approve: bool = False
    auto_upload: bool = False
    auto_approve_threshold: float = 0.0
    review_threshold: float = 0.0
    authorized: bool = False
    enabled: bool = True
    running: bool = False
    recording_state: str = "idle"
    recording_message: str | None = None
    active_session_id: int | None = None
    pipeline_enabled: bool | None = True
    schedule_enabled: bool | None = False
    auto_threshold_enabled: bool | None = False
    danmaku_sentiment_enabled: bool | None = True
    metadata: dict[str, Any] = Field(default_factory=dict)
    monitor: dict[str, Any] = Field(default_factory=dict)
    room_config: dict[str, Any] = Field(default_factory=dict)


class DashboardResponse(ApiContractModel):
    """仪表盘顶层概览响应。"""

    version: str
    rooms: list[DashboardRoomView]
    live_sources: list[LiveSourceDescriptorView]
    counts: DashboardCountsView


class RoomCreatedResponse(ApiContractModel):
    """新增直播间成功响应。"""

    id: int | None = None
    room_id: int | None = None
    platform: str = "bilibili"
    source_id: str | None = None
    title: str | None = None
    uploader_name: str | None = None


class RoomUpdatedResponse(ApiContractModel):
    """更新直播间配置响应。"""

    id: int | None = None
    highlight_threshold: float
    title: str | None = None
    uploader_name: str | None = None


class RoomLifecycleResponse(ApiContractModel):
    """直播间录制生命周期状态响应。"""

    status: str | None = None
    running: bool = False
    state: str = "idle"
    message: str | None = None
    session_id: int | None = None
    pipeline_enabled: bool | None = None


class ManualMarkerResponse(ApiContractModel):
    """直播中人工打点响应。"""

    candidate_id: int | None = None
    session_id: int | None = None
    status: str | None = None


class ScheduleItem(ApiContractModel):
    """录制预约条目。"""

    id: int
    room_id: int
    scheduled_at: str | datetime
    recurrent: str = ""
    enabled: bool = True
    triggered: bool = False
    room_title: str | None = None
    uploader_name: str | None = None


# ── 配置中心、设置与上传通知契约 ─────────────────────────────────────────


class ConfigurationFieldView(ApiContractModel):
    """配置中心单项参数元数据与当前值。"""

    key: str
    env: str | None = None
    schema_: dict[str, JsonValue] | None = Field(default=None, alias="schema")
    label: str = ""
    description: str = ""
    group: str = ""
    scope: str = "global"
    type: str = "string"
    enum: list[JsonValue] | None = None
    minimum: float | int | None = None
    maximum: float | int | None = None
    default: JsonValue = None
    baseline: JsonValue = None
    value: JsonValue = None
    saved: JsonValue = None
    effective: JsonValue = None
    configured: bool | None = None
    effective_configured: bool | None = None
    pending_restart: bool = False
    pending_service: bool = False
    pending: bool = False
    retained_snapshots: dict[str, int] = Field(default_factory=dict)
    secret: bool = False
    overridden: bool = False
    source: Literal["web", "environment", "default"] = "default"
    editable: bool = True
    reason: str | None = None
    effect: str = ""
    apply_mode: str = ""
    effect_description: str = ""
    persistence: str = "database"
    unit: str | None = None


class ConfigurationScopeView(ApiContractModel):
    """配置中心外部作用域导航项。"""

    id: str
    label: str
    url: str
    persistence: str
    effect: str | None = None


class ConfigurationViewResponse(ApiContractModel):
    """配置中心完整视图响应。"""

    revision: int
    runtime_revision: int
    fields: list[ConfigurationFieldView]
    scopes: list[ConfigurationScopeView]


class SettingsOverviewResponse(ApiContractModel):
    """运行时开关与启动端口设置概览。"""

    recording_pipeline_enabled: bool
    recording_pipeline_env_default: bool
    recording_pipeline_overridden: bool
    transcript_llm_refine_enabled: bool
    transcript_llm_refine_env_default: bool
    transcript_llm_refine_overridden: bool
    asr_task_max_concurrency: int
    asr_task_max_concurrency_env_default: int
    asr_task_max_concurrency_overridden: bool
    web_port: int
    current_web_port: int
    restart_required: bool
    biliup_enabled: bool
    auto_upload: bool
    upload_active: bool
    biliup_cmd_configured: bool
    clips_dir: str
    ready_dir: str


class UploadTaskItem(ApiContractModel):
    """上传任务队列条目。"""

    id: int
    clip_id: int
    uploader: str
    status: str
    publish_generation: int = 0
    attempts: int = 0
    scheduled_at: TimestampValue = None
    remote_id: str | None = None
    last_error: str | None = None
    created_at: TimestampValue = None
    updated_at: TimestampValue = None


class NotificationItem(ApiContractModel):
    """站内通知条目。"""

    id: int
    kind: str = "info"
    message: str
    created_at: float


class ClipsDirResponse(ApiContractModel):
    """打开本机成品切片目录响应。"""

    clips_dir: str


# ── 录制场次、转写、弹幕、候选与成片契约 ─────────────────────────────────


class PipelineProgressResponse(ApiContractModel):
    """分段处理流水线进度统计。"""

    total_segments: int = 0
    recorded: int = 0
    transcribed: int = 0
    scored: int = 0
    progress_pct: float = 0.0


class SessionSource(ApiContractModel):
    """场次来源，缺失关联时保留来源标签和标题状态。"""

    room_db_id: int | None
    room_id: int | None
    platform: str | None
    source_id: str | None
    uploader_name: str | None
    room_title: str | None
    source_label: str
    session_title: str | None
    title_snapshot: dict[str, JsonValue] | None
    title_state: str


class RecordingSessionItem(SessionSource):
    """录制会话列表条目。"""

    id: int
    status: str
    stream_format: str | None
    last_reconnected_at: TimestampValue
    segments: int
    pipeline_enabled: bool | None
    started_at: TimestampValue = None
    ended_at: TimestampValue = None
    reconnect_count: int = 0
    error_message: str | None = None


class SessionTimelineItem(SessionSource):
    """场次时间线概览和处理进度。"""

    session_id: int
    status: str
    started_at: TimestampValue
    ended_at: TimestampValue
    started_at_gmt8: TimestampValue
    ended_at_gmt8: TimestampValue
    duration_s: float | None
    segment_count: int
    highlight_count: int
    candidate_count: int
    hotspot_count: int
    hotspot_only_count: int
    timeline_count: int
    pending_review_count: int
    rejected_count: int
    processing_state: str
    timeline_url: str


class SessionHistoryItem(SessionSource):
    """已关联场次的历史聚合条目。"""

    session_id: int
    status: str
    started_at: TimestampValue
    ended_at: TimestampValue
    started_at_gmt8: TimestampValue
    ended_at_gmt8: TimestampValue
    transcript_count: int
    danmaku_count: int
    clip_count: int
    matching_count: int | None
    danmaku_evidence: dict[str, JsonValue]


class UnlinkedSessionHistoryItem(ApiContractModel):
    """未关联场次的合并分组，不推断所属房间。"""

    session_id: None
    status: Literal["unknown"]
    transcript_count: int
    clip_count: int
    session_title: str | None = None
    uploader_name: str | None = None
    platform: str | None = None
    started_at: TimestampValue = None
    ended_at: TimestampValue = None
    matching_count: int | None = None


class SegmentSummaryProgress(ApiContractModel):
    """同一场次连续摘要状态，分页和文本筛选不影响计数。"""

    status: Literal["pending", "ready", "partial_failed", "failed", "waiting_retry"]
    ready: int
    failed: int
    preserved: int
    retrying: int
    pending: int


class TranscriptItem(SessionSource):
    """分段语音转写条目。"""

    id: int
    segment_id: int | None = None
    session_id: int | None = None
    segment_seq: int | None = None
    text: str | None = None
    raw_text: str | None = None
    refined_text: str | None = None
    manual_text: str | None = None
    language: str | None = None
    backend: str | None = None
    primary_backend: str | None
    source_location: SourceLocation | None
    source_text: str | None
    corrections: list[dict[str, JsonValue]]
    scope: Literal["full_segment"]
    evidence_id: str | None
    timing_precision: Literal["word", "sentence", "segment", "unknown"]
    alignment_label: str | None = None
    source_start_s: float | None
    source_end_s: float | None
    summary: str | None
    refinement_summary: str
    summary_status: str | None = None
    summary_progress: SegmentSummaryProgress | None = None
    summary_retry_at: str | None = None
    context_summary: str | None = None
    summary_needs_context: bool | None = None
    summary_error: str | None = None
    llm_refined: bool
    result_type: JsonValue
    audio_evidence: JsonValue
    source_file_name: str | None
    source_mp4_available: bool
    revision: str | None = None
    created_at: TimestampValue = None


class DanmakuOverviewResponse(ApiContractModel):
    """弹幕热度概览与最近弹幕事件。"""

    available: bool = True
    total: int = 0
    recent: list[dict[str, Any]] = Field(default_factory=list)
    sessions: list[dict[str, Any]] = Field(default_factory=list)


class ClipItem(SessionSource):
    """成品切片条目。"""

    id: int
    candidate_id: int | None = None
    session_id: int | None = None
    display_number: int | None = None
    file_path: str
    cover_path: str | None
    publish_suggestion: str | None
    title: str | None = ""
    description: str | None = ""
    status: str = "generated"
    duration_s: float | None = 0.0
    file_size: int | None = None
    tags: list[str] = Field(default_factory=list)
    created_at: TimestampValue = None


class ClipSubmissionResponse(ApiContractModel):
    """成片发布或入队上传响应。"""

    status: str
    clip_id: int | None = None
    task_id: int | None = None
    job: WebJobItem | None = None


class ManualUploadConfirmResponse(ApiContractModel):
    """确认手动投稿完成响应。"""

    status: str
    clip_id: int


class SystemLogItem(ApiContractModel):
    """控制台系统日志，来源模块和事件名称允许缺失。"""

    id: int
    level: str
    module: str | None
    event: str | None
    message: str
    created_at: TimestampValue


class EventVariantItem(ApiContractModel):
    """事件的成品版本，未生成的文件和媒体信息可为空。"""

    id: int
    variant_type: str
    has_subtitles: bool
    resolution: str | None
    file_path: str | None
    file_hash: str | None
    render_status: str
    version_number: int
    duration_s: float | None
    created_at: TimestampValue


class CandidateItem(SessionSource):
    """高光候选列表条目。"""

    id: int
    session_id: int
    start_ts: str
    end_ts: str
    peak_ts: TimestampValue
    score: float
    highlight_score: float
    rule_score: float
    llm_score: float
    features: JsonValue
    status: str
    review_status: str | None = None
    reason: str | None = None


class BatchCandidateSuccessItem(ApiContractModel):
    """批量候选操作单项成功记录。"""

    candidate_id: int
    status: str
    job_id: str | None = None


class BatchCandidateFailureItem(ApiContractModel):
    """批量候选操作单项失败记录。"""

    candidate_id: int
    error: str


class BatchCandidatesResponse(ApiContractModel):
    """批量候选操作汇总响应。"""

    success: list[BatchCandidateSuccessItem]
    failed: list[BatchCandidateFailureItem]


# ── 任务队列、主题、插件、运维与人工审片契约 ─────────────────────────────


class TaskQueueItem(SessionSource):
    """持久化分段任务条目。"""

    id: int | None = None
    segment_id: int
    session_id: int
    stage: str
    attempts: int = 0
    max_retries: int = 3
    last_error: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    processing_time_ms: int | None
    total_elapsed_ms: int | None
    claimed_by: str | None = None
    candidate_id: int | None = None
    event_id: int | None = None
    clip_id: int | None = None


class TaskQueueResponse(ApiContractModel):
    """任务队列列表及 Worker 实时状态。"""

    tasks: list[TaskQueueItem]
    stats: dict[str, Any]


class TopicItem(ApiContractModel):
    """主题/合集条目。"""

    id: int
    session_id: int
    title: str | None
    summary: str | None
    keywords: JsonValue
    entities: JsonValue
    confidence: float
    status: str
    is_collection: bool
    event_count: int
    event_ids: list[int]
    created_at: TimestampValue
    source: SessionSource


class TopicEventLink(ApiContractModel):
    """主题中的事件关联及人工排序。"""

    event_id: int
    confidence: float
    sort_order: int
    is_manual: bool


class TopicDetail(TopicItem):
    """详情额外返回每条事件关联。"""

    events: list[TopicEventLink]


class TopicListResponse(ApiContractModel):
    """主题列表响应。"""

    topics: list[TopicItem]


class TopicSplitResponse(ApiContractModel):
    """拆分主题响应。"""

    status: str
    new_topic_id: int


class TopicClusterResponse(ApiContractModel):
    """场次候选主题聚类响应。"""

    status: str
    topics: list[TopicItem]


class PluginItem(ApiContractModel):
    """插件条目。"""

    id: str
    name: str = ""
    version: str = ""
    description: str = ""
    enabled: bool = False
    capabilities: list[str] = Field(default_factory=list)
    settings_page: bool = False
    has_settings: bool = False
    loaded: bool = False
    settings_url: str | None = None
    error: str | None = None


class PluginListResponse(ApiContractModel):
    """插件中心列表响应。"""

    plugins: list[PluginItem]
    scan_errors: list[dict[str, str]] = Field(default_factory=list)


class PluginSettingsResponse(ApiContractModel):
    """插件设置 Schema 与当前值响应。"""

    plugin: PluginItem | dict[str, Any] = Field(default_factory=dict)
    fields: list[dict[str, Any]] = Field(default_factory=list)


class AcceleratorStatus(ApiContractModel):
    """各计算模块的实际执行后端和当前线程上限。"""

    matching: str
    subtitles: str
    repetition: str
    clustering: str
    danmaku: str
    max_threads: int


class MonitorOverviewResponse(ApiContractModel):
    """运行状态运维面板响应。"""

    disk: dict[str, Any]
    raw_size_gb: float | None
    accelerators: AcceleratorStatus
    hf_endpoint_configured: bool
    clips_size_gb: float | None
    disk_safe: bool
    disk_safe_message: str
    cpu_percent: float | None = None
    memory: dict[str, Any]
    tasks: dict[str, Any]
    running_rooms: list[int]
    running_room_count: int
    monitor: dict[str, Any]
    recent_failures: list[dict[str, Any]]
    checked_at: float


class AsrBackendMetrics(ApiContractModel):
    """按引擎统计语音识别的请求和时延。"""

    calls: int
    successes: int
    failures: int
    failure_rate: float
    avg_duration: float
    p50_duration: float
    p95_duration: float


class AsrTiming(ApiContractModel):
    """语音处理阶段的耗时与中断统计。"""

    samples: int
    completed: int
    interrupted: int
    total_seconds: float
    last_seconds: float


class AsrReviewMetrics(ApiContractModel):
    """语音复核的执行与采用情况。"""

    triggered: int
    succeeded: int
    failed: int
    text_modified: int
    kept_base: int
    adopted_review: int
    manual_needed: int
    trigger_rate: float
    adoption_rate: float


class AsrMetricsResponse(ApiContractModel):
    """语音识别监控快照。"""

    backends: dict[str, AsrBackendMetrics]
    timings: dict[str, AsrTiming]
    review: AsrReviewMetrics
    oom_count: int
    fallback_count: int
    rtf_avg: float
    rtf_p95: float
    rtf_samples: int


class AsrModelInfo(ApiContractModel):
    """语音模型的运行进程、设备和使用状态。"""

    key: str | None = None
    model_id: str
    device: str | None = None
    is_loaded: bool | None = None
    loaded_at: float | None = None
    last_used_at: float | None = None
    load_duration: float | None = None
    gpu_memory_mb: float | None = None
    keep_loaded: bool | None = None
    revision: str | None = None
    active_users: int | None = None
    pid: int | None
    stage: str
    task: dict[str, JsonValue]


class AsrModelsResponse(ApiContractModel):
    """当前由子进程报告的语音模型。"""

    models: list[AsrModelInfo]


class DiskMaintenanceResponse(ApiContractModel):
    """手动触发磁盘维护结果。"""

    status: str | None = None
    freed_bytes: int | None = None


class ReviewQueueResponse(ApiContractModel):
    """人工审片队列分页响应。"""

    actor: str
    role: str
    blind_mode: bool
    offset: int
    limit: int
    items: list[dict[str, Any]]
    total: int
    has_more: bool = False
    counts: dict[str, int] = Field(default_factory=dict)


class ReviewAuditResponse(ApiContractModel):
    """人工审片审计日志响应。"""

    items: list[dict[str, Any]] = Field(default_factory=list)


class ReviewDetailResponse(ApiContractModel):
    """单条候选审片工作台完整上下文响应。"""

    source: SessionSource
    source_location: SourceLocation | None
    editorial: EditorialPresentation | None
    transcript: dict[str, JsonValue] | None
    danmaku_buckets: list[dict[str, JsonValue]]
    danmaku_window: dict[str, JsonValue]
    features: dict[str, JsonValue]
    score_breakdown: list[dict[str, JsonValue]]
    danmaku_explain: dict[str, JsonValue]
    prev_candidates: list[dict[str, JsonValue]]
    next_candidates: list[dict[str, JsonValue]]
    existing_clips: list[dict[str, JsonValue]]
    candidate: dict[str, Any]
    viewer: dict[str, Any]
    workflow: dict[str, Any]
    boundary: dict[str, Any] = Field(default_factory=dict)
    preview_url: str | None = None
    media_url: str | None = None


class ReviewMutationResponse(ApiContractModel):
    """审片动作（领取、释放、草稿、边界调整、撤销、提交、重渲染）响应。"""

    undone: str | None = None
    review_status: str | None = None
    adjusted_start_ts: TimestampValue = None
    adjusted_end_ts: TimestampValue = None
    event_id: int | None = None
    duration_s: float | None = None
    reason: str | None = None
    version: str | None = None
    start_ts: TimestampValue = None
    end_ts: TimestampValue = None
    status: str | None = None
    candidate_id: int | None = None
    released: bool | None = None
    claim: dict[str, Any] | None = None
    draft: dict[str, Any] | None = None
    boundary: dict[str, Any] | None = None
    job: WebJobItem | None = None


class WaveformResponse(ApiContractModel):
    """审片音频波形峰值响应。"""

    peaks: list[float] = Field(default_factory=list)
    duration_s: float | None = 0.0
    sample_rate: int | None = None
    error: str | None = None


class RecordingImportsListResponse(ApiContractModel):
    """本地录播导入列表响应。"""

    imports: list[dict[str, Any]] = Field(default_factory=list)
    max_video_bytes: int = 0
    max_comment_bytes: int = 0
    engine: str = ""
    local_links: bool = False


class ImportJobAcceptedResponse(ApiContractModel):
    """启动本地录播导入预处理响应。"""

    job: WebJobItem
    session_id: int | None = None


class SessionActionRequestedResponse(ApiContractModel):
    """场次级重分析或总结重生成登记响应。"""

    session_id: int
    requested: bool


class TranscriptCorrectionResponse(ApiContractModel):
    """人工纠错已保存的记录、词典变更和重分析登记状态。"""

    transcript_id: int
    session_id: int
    learned_aliases: dict[str, str]
    reanalysis: SessionActionRequestedResponse


class RetranscribeResponse(ApiContractModel):
    """分段重新转写受理响应。"""

    transcript_id: int | None = None
    segment_id: int | None = None
    task_id: int | None = None


# ── 补充全站 JSON 路由契约（消除全站剩余泛化 object） ────────────────────


class AnalyticsOverviewResponse(ApiContractModel):
    """数据分析总览、得分分布、日趋势与房间排行。"""

    overview: dict[str, Any]
    score_distribution: list[dict[str, Any]] | dict[str, Any]
    daily_trend: list[dict[str, Any]] | dict[str, Any]
    room_ranking: list[dict[str, Any]]


class CookieStatusResponse(ApiContractModel):
    """Bilibili Cookie 状态响应。"""

    has_cookie: bool = False
    uid: str | int | None = None
    hint: str | None = None


class BrowserLoginTaskResponse(ApiContractModel):
    """服务器桌面浏览器登录任务状态响应。"""

    task_id: int | None = None
    status: str = ""
    error: str | None = None


class QrCodeLoginResponse(ApiContractModel):
    """网页二维码登录状态响应。"""

    task_id: str | None = None
    status: str = "idle"
    qrcode: str | None = None
    error: str | None = None
    expires_in: float | int | None = None


class TemplateCreatedResponse(ApiContractModel):
    """新建字幕或片头片尾模板响应。"""

    id: int | None = None
    name: str


class TemplateDetailResponse(ApiContractModel):
    """字幕或片头片尾模板详情响应。"""

    id: int | None = None
    name: str = ""
    is_default: bool = False


class AssImportResponse(ApiContractModel):
    """导入 ASS 字幕模板文件响应。"""

    imported: list[dict[str, Any]] | int


class LlmProvidersViewResponse(ApiContractModel):
    """旧版多大模型服务商对外脱敏视图。"""

    providers: list[dict[str, Any]]
    active_count: int


class LlmProvidersTestResponse(ApiContractModel):
    """旧版多大模型连通测试响应。"""

    results: list[dict[str, Any]]


class MetricsOverviewResponse(ApiContractModel):
    """实时运行指标快照与最近 60 点历史。"""

    current: dict[str, Any]
    history: list[dict[str, Any]] = Field(default_factory=list)


class TrendsOverviewResponse(ApiContractModel):
    """网感资料库概览响应。"""

    items: list[dict[str, Any]] = Field(default_factory=list)


class TrendCollectResponse(ApiContractModel):
    """立即采集网感资料响应。"""

    status: str | None = None
    count: int | None = None


class CollectionClip(ApiContractModel):
    """合集可选用的成品。"""

    id: int
    file_path: str
    duration_s: float | None
    title: str | None


class CollectionEvent(ApiContractModel):
    """合集编辑器按章节顺序展示的事件。"""

    event_id: int
    candidate_id: int
    score: float
    reason: str | None
    start_ts: TimestampValue
    end_ts: TimestampValue
    duration_s: float
    clip: CollectionClip | None
    sort_order: int
    chapter_title: str | None


class CollectionOverlap(ApiContractModel):
    """相邻事件重叠或间隔。"""

    index: int
    overlap_s: float
    gap_s: float | None = None
    mergeable: bool


class CollectionDetailResponse(ApiContractModel):
    """合集编辑详情响应。"""

    topic: TopicDetail
    events: list[CollectionEvent]
    overlaps: list[CollectionOverlap]
    total_duration_s: float = 0.0


class CollectionCopywriterResponse(ApiContractModel):
    """合集文案生成响应。"""

    title: str | None = None
    description: str | None = None
    tags: list[str] = Field(default_factory=list)


class EmailNotificationStatusResponse(ApiContractModel):
    """邮箱通知与验证码状态响应。"""

    verified: bool | None = None
    challenge_id: str | None = None


class LarkTestResponse(ApiContractModel):
    """飞书通知测试响应。"""

    ok: bool


class SessionTitlesResponse(ApiContractModel):
    """场次标题快照与变更记录响应。"""

    snapshot: dict[str, Any] | None = None
    changes: list[dict[str, Any]] = Field(default_factory=list)


class KnowledgeRebuildResponse(ApiContractModel):
    """知识库全文索引重建响应。"""

    revisions: int


class EditorialVersionRestoreResponse(ApiContractModel):
    """采用重评版本响应。"""

    revision: int
