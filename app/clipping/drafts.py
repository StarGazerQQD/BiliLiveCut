# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from pydantic import JsonValue
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.selectable import Exists
from sqlmodel import Session, SQLModel, select

from app.clipping._portrait import portrait_policy
from app.core.cancellation import OperationCancelledError
from app.core.paths import storage_path_aliases
from app.core.process_control import ProcessCancelledError
from app.db.entities import (
    CandidateStatus,
    ClipStatus,
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
)
from app.jobs.contracts import JobCancelled


@dataclass(slots=True)
class ClipDraft:
    """已完成计算、尚未正式发布的主片和派生版本。"""

    clip: FinalClip
    variants: list[ClipVariant]
    input_fingerprint: str
    artifacts: tuple[Path, ...] = ()
    published_fingerprint: str | None = None
    copy_prepared: bool = False


@contextmanager
def publication(artifacts: tuple[Path, ...]) -> Iterator[None]:
    """发布失败时清理本次未引用草稿，保留已经正式提交的文件。"""
    from app.db.session import get_session

    completed = False
    try:
        yield
        completed = True
    finally:
        if not completed and artifacts:
            interruption = sys.exception()
            try:
                with get_session() as db:
                    paths = [alias for path in artifacts for alias in storage_path_aliases(path)]
                    referenced = db.exec(
                        select(FinalClip.id).where(FinalClip.file_path.in_(paths) | FinalClip.cover_path.in_(paths))
                    ).first()
                    variant = db.exec(
                        select(ClipVariant.id).where(
                            ClipVariant.file_path.in_(paths) | ClipVariant.cover_path.in_(paths)
                        )
                    ).first()
                if referenced is None and variant is None:
                    for path in artifacts:
                        path.unlink(missing_ok=True)
            except (OSError, SQLAlchemyError) as cleanup_error:
                if isinstance(interruption, (OperationCancelledError, ProcessCancelledError, JobCancelled)):
                    logger.opt(exception=cleanup_error).error("出片取消后草稿清理失败，保留文件待清理")
                    raise interruption from cleanup_error
                raise


@contextmanager
def staged_export(output: Path, prefix: str) -> Iterator[tuple[Path, Callable[[], None]]]:
    """在成片同卷暂存，调用方在结果事务内完成复核后发布，提交失败时回收。"""
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=prefix) as work, ExitStack() as rollback:
        staged = Path(work) / "result.mp4"

        def publish() -> None:
            if output.exists() or output.is_symlink():
                raise FileExistsError("成片输出已存在，拒绝覆盖")
            staged.rename(output)
            rollback.enter_context(publication((output,)))

        yield staged, publish


def _snapshot(model: SQLModel) -> dict[str, JsonValue]:
    values = model.model_dump(mode="json")
    for name in type(model).model_fields:
        value = getattr(model, name)
        if isinstance(value, datetime):
            # SQLite 以 UTC-naive 读回时间，同一事实不能因对象是否刚写入而改变指纹。
            normalized = value if value.tzinfo is None else value.astimezone(UTC).replace(tzinfo=None)
            values[name] = normalized.isoformat(timespec="microseconds")
    return values


def input_fingerprint(db: Session, candidate_id: int, *, after_publication: bool = False) -> str:
    """记录领域输入快照，提交时拒绝人工修改后的迟到计算。"""
    candidate = db.get(HighlightCandidate, candidate_id)
    if candidate is None:
        raise ValueError(f"候选不存在: id={candidate_id}")
    event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
    values = _snapshot(candidate)
    if after_publication:
        values["status"] = CandidateStatus.CLIPPED
    data = {
        "candidate": values,
        "event": _snapshot(event) if event is not None else None,
    }
    policy = portrait_policy(db, candidate)
    if policy.mode != "inherit":
        data["portrait"] = policy.model_dump()
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _version_fields(variant: ClipVariant) -> dict[str, JsonValue]:
    return {k: v for k, v in _snapshot(variant).items() if k not in {"id", "created_at", "render_config_hash"}}


def version_fingerprint(variant: ClipVariant, inputs: dict[str, JsonValue]) -> str:
    """绑定输入、渲染选项和独占产物，区分主动再生成与同一次登记重放。"""
    data = {"inputs": inputs, "output": _version_fields(variant)}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def is_collection_clip() -> Exists:
    """合集通过首章候选追溯场次，按版本路径与该候选自身的成片区分。"""
    return (
        select(ClipVariant.id)
        .join(HighlightEvent, HighlightEvent.id == ClipVariant.event_id)
        .where(
            HighlightEvent.candidate_id == FinalClip.candidate_id,
            ClipVariant.variant_type == ClipVariantType.COLLECTION_CHAPTER,
            ClipVariant.file_path == FinalClip.file_path,
        )
        .correlate(FinalClip)
        .exists()
    )


def register_variant(db: Session, variant: ClipVariant, *, replay: bool = False) -> ClipVariant:
    """仅复用同一事件、类型和版本的完整记录，禁止覆盖已有产物。"""
    if not variant.render_config_hash:
        raise ValueError("缺少渲染版本指纹")
    existing = db.exec(
        select(ClipVariant).where(
            ClipVariant.event_id == variant.event_id,
            ClipVariant.variant_type == variant.variant_type,
            ClipVariant.render_config_hash == variant.render_config_hash,
        )
    ).one_or_none()
    if existing is not None:
        if _version_fields(existing) != _version_fields(variant):
            raise ValueError("已登记的渲染版本与本次产物不一致")
        return existing
    if replay:
        raise ValueError("重放的成片缺少已登记的渲染版本")
    db.add(variant)
    return variant


def publish_draft(db: Session, draft: ClipDraft) -> FinalClip:
    """在调用方写事务内验证输入并登记全部正式结果，不自行提交。"""
    clip = draft.clip
    fingerprint = input_fingerprint(db, clip.candidate_id)
    existing = db.exec(
        select(FinalClip).where(FinalClip.candidate_id == clip.candidate_id, FinalClip.file_path == clip.file_path)
    ).one_or_none()
    if existing is not None and fingerprint == draft.published_fingerprint:
        if (
            existing.status != ClipStatus.GENERATED
            or existing.content_hash != clip.content_hash
            or existing.cover_path != clip.cover_path
        ):
            raise ValueError("已登记的成片与本次草稿不一致")
        for variant in draft.variants:
            register_variant(db, variant, replay=True)
        return existing
    if fingerprint != draft.input_fingerprint:
        raise ValueError("候选或审核内容已改变，拒绝发布旧输入生成的成片")
    if existing is not None:
        raise ValueError("成片路径已经登记，拒绝覆盖")
    candidate = db.get(HighlightCandidate, clip.candidate_id)
    assert candidate is not None
    if candidate.status == CandidateStatus.REJECTED:
        raise ValueError("候选已被拒绝，不能发布成片")
    db.add(clip)
    db.flush()
    for variant in draft.variants:
        register_variant(db, variant)
    candidate.status = CandidateStatus.CLIPPED
    db.add(candidate)
    db.flush()
    return clip
