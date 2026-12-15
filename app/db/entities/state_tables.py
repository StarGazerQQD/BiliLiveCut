"""数据库实体 — Web 后台作业关系表与互动索引关系表（T3.1）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Index, UniqueConstraint
from sqlmodel import Field, SQLModel

from app.db.entities.base import UTC_DATETIME, utcnow


class WebJobRecord(SQLModel, table=True):
    """Web 后台作业持久化状态表(``web_jobs``)，替代原 ``app_settings`` 中的 ``web_job:*`` 大键值扫描。"""

    __tablename__ = "web_jobs"

    job_id: str = Field(primary_key=True, description="作业全局唯一标识")
    owner: str = Field(index=True, description="发起用户或权限主体")
    job_type: str = Field(index=True, description="作业处理器类型")
    status: str = Field(index=True, description="生命周期状态 queued/running/cancelling/succeeded/failed/cancelled")
    dedup_key: str = Field(default="", description="同主体同类型下的可选幂等去重键")
    attempt: int = Field(default=1, description="当前执行代次")
    updated_at: str = Field(index=True, description="ISO-8601 UTC 更新时间戳")
    payload_json: str = Field(description="完整校验后的 JobData JSON 载荷")

    __table_args__ = (
        Index("ix_web_jobs_dedup_active", "owner", "job_type", "dedup_key", "status"),
        Index("ix_web_jobs_owner_updated", "owner", "updated_at"),
    )


class InteractionIndexStateRow(SQLModel, table=True):
    """场次互动索引发布状态表(``interaction_index_states``)，替代 ``interaction:v1:index:*``。"""

    __tablename__ = "interaction_index_states"

    session_id: int = Field(primary_key=True, description="录制场次 ID")
    origin: str = Field(index=True, description="场次知识作用域标识")
    community: str = Field(index=True, description="社区/主播作用域稳定标识")
    state_json: str = Field(description="IndexState 序列化 JSON")
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTC_DATETIME)


class InteractionEventRow(SQLModel, table=True):
    """场次互动与语音句子快照表(``interaction_events``)，替代 ``interaction:v1:event:*``。"""

    __tablename__ = "interaction_events"

    id: int | None = Field(default=None, primary_key=True)
    session_id: int = Field(index=True, description="所属录制场次 ID")
    event_id: str = Field(index=True, description="跨重建稳定的事件哈希 ID")
    digest: str = Field(description="EventRecord JSON 内容摘要")
    kind: str = Field(index=True, description="事件种类 chat/gift/sc/guard/speech")
    source: str = Field(index=True, description="证据来源 archive/database/transcript")
    actor: str = Field(default="", description="发言者昵称")
    uid: str = Field(default="", index=True, description="平台用户 UID 字符串")
    upstream: str = Field(default="", index=True, description="上游原始单号或消息编号")
    revision: str = Field(default="", index=True, description="关联转写修订 ID（仅 speech）")
    stamp: str = Field(default="", index=True, description="排序与时间范围筛选用 ISO 时间戳")
    record_ord: int | None = Field(default=None, description="同时间戳下的档案行序（无则为 NULL）")
    offset_ord: float | None = Field(default=None, description="同转写修订内的句偏移（无则为 NULL）")
    body_text: str = Field(default="", description="供 FTS5 与字面检索的正文")
    record_json: str = Field(description="完整 EventRecord JSON")

    __table_args__ = (
        UniqueConstraint("session_id", "event_id", "digest", name="uq_interaction_event_digest"),
        Index("ix_interaction_events_session_kind_stamp", "session_id", "kind", "stamp"),
    )


class InteractionMemberRow(SQLModel, table=True):
    """场次互动快照成员关系表(``interaction_members``)，替代 ``interaction:v1:members:*`` 与 ``json_each``。"""

    __tablename__ = "interaction_members"

    session_id: int = Field(primary_key=True, description="所属录制场次 ID")
    event_id: str = Field(primary_key=True, index=True, description="稳定事件 ID")
    digest: str = Field(description="当前或历史归属的内容摘要")
    active: bool = Field(default=True, index=True, description="是否属于当前最新发布快照")

    __table_args__ = (Index("ix_interaction_members_session_active", "session_id", "active"),)


class InteractionEdgeRow(SQLModel, table=True):
    """互动回应有向边修订表(``interaction_edges``)，替代 ``interaction:v1:edge:*``。"""

    __tablename__ = "interaction_edges"

    edge_id: str = Field(primary_key=True, description="有向关系稳定 ID")
    version: int = Field(primary_key=True, description="递增修订号")
    source_event_id: str = Field(index=True, description="起点事件 ID")
    target_event_id: str = Field(index=True, description="终点事件 ID")
    relation: str = Field(index=True, description="关系类型 reply/thanks/fulfillment")
    state: str = Field(index=True, description="审核状态 pending/confirmed/rejected/withdrawn")
    at_iso: str = Field(index=True, description="修订时间 ISO 字符串")
    is_latest: bool = Field(default=True, index=True, description="是否为该边的最新生效修订")
    edge_json: str = Field(description="完整 Edge JSON")

    __table_args__ = (
        Index("ix_interaction_edges_latest_source", "is_latest", "source_event_id", "state"),
        Index("ix_interaction_edges_latest_target", "is_latest", "target_event_id", "state"),
    )
