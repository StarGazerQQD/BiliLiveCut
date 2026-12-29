# ruff: noqa: D100
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import String, cast, func, or_, update
from sqlmodel import Session, select

from app.core.cancellation import cancellation_requested
from app.core.paths import resolve_storage_path, storage_path_aliases, storage_root
from app.db.candidate_origin import is_chronicle_candidate, is_chronicle_event, is_chronicle_key
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    ClipStatus,
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    RenderStatus,
    ReviewStatus,
)
from app.db.session import get_session
from app.pipeline.rejection import chronicle_rejection_target, sync_chronicle_rejection
from app.recording.session_storage import get_locations

_BATCH_SIZE = 32
_CURSOR_KEY = "rejected_cleanup:cursor"
_RECEIPT_PREFIX = "rejected_cleanup:clip:"


class _Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: int = Field(default=0, ge=0)
    clip_id: int = Field(default=0, ge=0)


class _Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_path: str
    cover_path: str | None


def _snapshot() -> list[tuple[int, FinalClip | None]]:
    with get_session(operation="rejected_cleanup_snapshot") as db:
        stored = db.get(AppSetting, _CURSOR_KEY)
        cursor = _Cursor.model_validate_json(stored.value) if stored else _Cursor()
        rows = db.exec(
            select(HighlightCandidate.id, FinalClip)
            .outerjoin(FinalClip, FinalClip.candidate_id == HighlightCandidate.id)
            .where(
                or_(
                    HighlightCandidate.status == CandidateStatus.REJECTED,
                    (HighlightCandidate.status == CandidateStatus.CLIPPED)
                    & is_chronicle_candidate()
                    & (FinalClip.status == ClipStatus.REJECTED),
                ),
                ~select(AppSetting.key)
                .where(AppSetting.key == "library_rebuild:session:" + cast(HighlightCandidate.session_id, String))
                .exists(),
                or_(
                    HighlightCandidate.id > cursor.candidate_id,
                    (HighlightCandidate.id == cursor.candidate_id) & (FinalClip.id > cursor.clip_id),
                ),
            )
            .order_by(HighlightCandidate.id, FinalClip.id)
            .limit(_BATCH_SIZE)
        ).all()
        return [(candidate_id, clip) for candidate_id, clip in rows]


@dataclass(frozen=True)
class _Removal:
    clip: FinalClip
    variants: tuple[ClipVariant, ...]
    derivatives: tuple[str, ...]
    aliases: tuple[str, ...]


def _checked_path(value: str) -> Path:
    resolved = resolve_storage_path(value)
    path = Path(value)
    if resolved != (path if path.is_absolute() else storage_root() / path):
        raise ValueError("登记路径经过符号链接或目录跳转")
    return resolved


def _plan(clip: FinalClip, variants: list[ClipVariant], allowed_root: Path) -> _Removal:
    """只认同一事件已登记的主文件及渲染器明确生成的派生文件。"""
    aliases: set[str] = set()
    for value in (clip.file_path, clip.cover_path):
        if value:
            _checked_path(value).relative_to(allowed_root)
            aliases.update(storage_path_aliases(value))
    owned: list[ClipVariant] = []
    derivatives: dict[Path, str] = {}
    suffixes = {
        ClipVariantType.ARCHIVE: "_archive.mp4",
        ClipVariantType.COMPRESSED: "_compressed.mp4",
        ClipVariantType.SUBTITLED: "_subtitled.mp4",
        ClipVariantType.NO_SUBTITLES: "_clean.mp4",
    }
    if clip.status == ClipStatus.REJECTED and clip.file_path and variants:
        main = _checked_path(clip.file_path)
        covers = storage_path_aliases(clip.cover_path) if clip.cover_path else ()
        for variant in variants:
            if not variant.file_path or (variant.cover_path and variant.cover_path not in covers):
                continue
            path = _checked_path(variant.file_path)
            if path == main and variant.variant_type in {
                ClipVariantType.SINGLE,
                ClipVariantType.COLLECTION_CHAPTER,
                ClipVariantType.SUBTITLED,
                ClipVariantType.NO_SUBTITLES,
            }:
                owned.append(variant)
                continue
            suffix = suffixes.get(variant.variant_type)
            if suffix and path == main.with_name(main.stem + suffix):
                owned.append(variant)
                derivatives[path] = variant.file_path
                aliases.update(storage_path_aliases(variant.file_path))
    return _Removal(clip, tuple(owned), tuple(derivatives.values()), tuple(aliases))


def _variants(rows: list[tuple[int, FinalClip | None]]) -> dict[int, list[ClipVariant]]:
    grouped: dict[int, list[ClipVariant]] = {}
    ids = {cid for cid, clip in rows if clip and clip.status == ClipStatus.REJECTED}
    if ids:
        with get_session(operation="rejected_cleanup_variants") as db:
            for cid, variant in db.exec(
                select(HighlightEvent.candidate_id, ClipVariant)
                .join(ClipVariant, ClipVariant.event_id == HighlightEvent.id)
                .where(
                    HighlightEvent.candidate_id.in_(ids),
                    or_(
                        HighlightEvent.review_status.in_([ReviewStatus.REJECTED, ReviewStatus.NOT_EXCITING]),
                        is_chronicle_event(),
                    ),
                    ClipVariant.render_status == RenderStatus.DONE,
                )
            ):
                grouped.setdefault(cid, []).append(variant)
    return grouped


def _can_delete(db: Session, candidate_id: int, plan: _Removal) -> bool:
    from app.pipeline.storage_lifecycle import _clip_is_protected

    snapshot = plan.clip
    candidate = db.get(HighlightCandidate, candidate_id)
    current = db.get(FinalClip, snapshot.id)
    if (
        candidate is None
        or get_locations(db, candidate.session_id).source_session_id is not None
        or current is None
        or current.candidate_id != candidate_id
        or (current.file_path, current.cover_path, current.status)
        != (snapshot.file_path, snapshot.cover_path, snapshot.status)
    ):
        return False
    event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
    # 普通合集可能共享一个真实候选，不能把它的章节当作单片自有文件。
    chapter = any(v.variant_type == ClipVariantType.COLLECTION_CHAPTER for v in plan.variants)
    if is_chronicle_key(candidate.dedup_hash):
        if not chapter or not chronicle_rejection_target(db, current, candidate, event):
            return False
    elif chapter or candidate.status != CandidateStatus.REJECTED:
        return False
    elif event is not None and (
        event.session_id != candidate.session_id
        or event.review_status not in {ReviewStatus.REJECTED, ReviewStatus.NOT_EXCITING}
    ):
        return False
    for variant in plan.variants:
        current_variant = db.get(ClipVariant, variant.id)
        if (
            event is None
            or variant.event_id != event.id
            or current_variant is None
            or current_variant.model_dump() != variant.model_dump()
        ):
            return False
    stored = db.get(AppSetting, f"{_RECEIPT_PREFIX}{snapshot.id}")
    if stored is not None:
        receipt = _Receipt.model_validate_json(stored.value)
        if (receipt.file_path, receipt.cover_path) == (snapshot.file_path, snapshot.cover_path):
            return False
    return not _clip_is_protected(
        db, current, aliases=plan.aliases, owned_variant_ids=tuple(v.id for v in plan.variants)
    )


def _save_result(cursor: _Cursor, successful: list[_Removal], candidates: set[int]) -> None:
    with get_session(operation="rejected_cleanup_result") as db:
        for plan in successful:
            snapshot = plan.clip
            if not _can_delete(db, snapshot.candidate_id, plan):
                continue
            if any(v.variant_type == ClipVariantType.COLLECTION_CHAPTER for v in plan.variants):
                sync_chronicle_rejection(db, snapshot)
            for variant in plan.variants:
                current = db.get_one(ClipVariant, variant.id)
                current.file_path = None
                current.cover_path = None
                current.render_status = RenderStatus.CLEANED
            db.merge(
                AppSetting(
                    key=f"{_RECEIPT_PREFIX}{snapshot.id}",
                    value=_Receipt(
                        file_path=snapshot.file_path,
                        cover_path=snapshot.cover_path,
                    ).model_dump_json(),
                )
            )
        db.merge(AppSetting(key=_CURSOR_KEY, value=cursor.model_dump_json()))
        db.flush()
        completed_scan = set(candidates)
        if (
            cursor.candidate_id in completed_scan
            and db.exec(
                select(FinalClip.id)
                .where(
                    FinalClip.candidate_id == cursor.candidate_id,
                    FinalClip.id > cursor.clip_id,
                )
                .limit(1)
            ).first()
            is not None
        ):
            completed_scan.remove(cursor.candidate_id)
        if not completed_scan:
            return
        # 旧批次的成功记录只证明其绑定路径已删除；新成片或新封面必须有自己的成功记录。
        pending = (
            select(FinalClip.id)
            .outerjoin(AppSetting, AppSetting.key == _RECEIPT_PREFIX + cast(FinalClip.id, String))
            .where(
                FinalClip.candidate_id == HighlightCandidate.id,
                or_(
                    AppSetting.key.is_(None),
                    func.json_extract(AppSetting.value, "$.file_path").is_distinct_from(FinalClip.file_path),
                    func.json_extract(AppSetting.value, "$.cover_path").is_distinct_from(FinalClip.cover_path),
                    FinalClip.status.in_([ClipStatus.PUBLISHED, ClipStatus.READY, ClipStatus.REVIEWING]),
                ),
            )
            .exists()
        )
        db.execute(
            update(HighlightCandidate)
            .where(
                HighlightCandidate.id.in_(completed_scan),
                HighlightCandidate.status == CandidateStatus.REJECTED,
                ~pending,
            )
            .values(status=CandidateStatus.CLEANED)
        )


def cleanup_batch(allowed_root: Path) -> int:
    """在调用方的独占媒体门内执行固定上限批次，文件操作不持有数据库连接。"""
    from app.pipeline.storage_lifecycle import _safe_unlink

    if cancellation_requested():
        return 0
    rows = _snapshot()
    if not rows:
        _save_result(_Cursor(), [], set())
        return 0
    variants = _variants(rows)
    plans: dict[int, _Removal] = {}
    for candidate_id, clip in rows:
        if cancellation_requested():
            return 0
        if clip is not None:
            try:
                plans[clip.id] = _plan(clip, variants.get(candidate_id, []), allowed_root.resolve())
            except (ValueError, OSError, RuntimeError) as exc:
                logger.warning("淘汰成片路径无法核实，保留文件 clip_id={} error={}", clip.id, type(exc).__name__)
    # 独占门内一次复核本批引用；关闭连接后才开始可能受慢存储阻塞的删除。
    with get_session(operation="rejected_cleanup_protection") as db:
        deletable_ids = {clip_id for clip_id, plan in plans.items() if _can_delete(db, plan.clip.candidate_id, plan)}
    successful: list[_Removal] = []
    candidates: set[int] = set()
    cursor: _Cursor | None = None
    cleaned = 0
    for candidate_id, clip in rows:
        if cancellation_requested():
            break
        cursor = _Cursor(candidate_id=candidate_id, clip_id=clip.id if clip is not None else 0)
        candidates.add(candidate_id)
        if clip is None:
            continue
        if clip.id not in deletable_ids or cancellation_requested():
            continue
        plan = plans[clip.id]
        if not all(not cancellation_requested() and _safe_unlink(path, allowed_root) for path in plan.derivatives):
            continue
        removed = not clip.file_path or _safe_unlink(clip.file_path, allowed_root)
        if clip.file_path and removed:
            cleaned += 1
        if cancellation_requested():
            break
        cover_removed = not clip.cover_path or _safe_unlink(clip.cover_path, allowed_root)
        if removed and cover_removed:
            successful.append(plan)
    if cursor is not None:
        _save_result(cursor, successful, candidates)
    if cleaned:
        logger.info("本批清理 {} 个被拒绝候选的切片文件，后续维护按游标继续。", cleaned)
    return cleaned
