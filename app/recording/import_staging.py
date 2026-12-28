# ruff: noqa: D100
from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, insert
from sqlmodel import Session, select

from app.db import job_store
from app.db.entities import AppSetting, Danmaku, LiveRoom, RecordingSession
from app.db.import_records import STAGING_PREFIX, ImportRecord, get_import, next_room_id
from app.db.session import get_session
from app.jobs.context import JobContext
from app.jobs.contracts import JobAttempt, JobData
from app.recording.import_comments import CommentReport
from app.recording.session_storage import available_storage_id

_BATCH_SIZE = 1000


class ImportStage(BaseModel):
    """唯一的场次和来源预留，随导入结果一起撤销。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    import_id: str
    job_id: str
    attempt: int = Field(gt=0)
    session_id: int = Field(gt=0)
    room_id: int = Field(gt=0)


def _check_job(db: Session, attempt: JobAttempt, import_id: str) -> None:
    job = job_store.require_running(db, attempt)
    if job["type"] != "local_import" or job["payload"].get("import_id") != import_id:
        raise ValueError("导入作业与来源不匹配")


def _check_unpublished(db: Session, stage: ImportStage) -> None:
    if (
        get_import(stage.import_id, db).session_id is not None
        or db.get(RecordingSession, stage.session_id) is not None
        or db.get(LiveRoom, stage.room_id) is not None
    ):
        raise ValueError("导入预留编号已有正式记录，已停止处理")


def discard_comments(import_id: str, attempt: JobAttempt, *, progress: Callable[[], None] | None = None) -> None:
    """每次仅清理与当前作业和预留编号均匹配的未发布弹幕。"""
    while True:
        with get_session() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            marker = db.get(AppSetting, STAGING_PREFIX + import_id)
            if marker is None:
                return
            stage = ImportStage.model_validate_json(marker.value)
            if stage.import_id != import_id or stage.job_id != attempt.job_id or stage.attempt > attempt.number:
                raise ValueError("暂存弹幕与导入作业不匹配")
            _check_unpublished(db, stage)
            ids = (
                select(Danmaku.id)
                .where(Danmaku.session_id == stage.session_id, Danmaku.room_id == stage.room_id)
                .limit(_BATCH_SIZE)
            )
            removed = db.connection().execute(delete(Danmaku).where(Danmaku.id.in_(ids)))
            if removed.rowcount == 0:
                db.delete(marker)
                return
        if progress:
            progress()


def discard_unpublished(
    import_id: str, *, recovering: bool = False, progress: Callable[[], None] | None = None
) -> None:
    """在删除清单或独占恢复前核对暂存批次，缺失归属时保留原始文件。"""
    with get_session() as db:
        marker = db.get(AppSetting, STAGING_PREFIX + import_id)
        if marker is None:
            return
        stage = ImportStage.model_validate_json(marker.value)
        record = get_import(import_id, db)
    job = job_store.get_job(stage.job_id)
    if (
        stage.import_id != import_id
        or record.job_id not in {None, stage.job_id}
        or not job
        or job["owner"] != record.owner
        or job["type"] != "local_import"
        or job["payload"].get("import_id") != import_id
        or job["attempt"] < stage.attempt
        or job["status"] == "succeeded"
        or (not recovering and job["status"] not in {"failed", "cancelled"})
    ):
        raise ValueError("暂存数据与作业不匹配，已保留导入记录")
    discard_comments(import_id, JobAttempt(job["id"], job["attempt"]), progress=progress)


def recover_stages(progress: Callable[[], None] | None = None) -> None:
    """取得作业执行锁后清理中断批次，包括清理失败后已进入终态的作业。"""
    with get_session() as db:
        keys = db.exec(select(AppSetting.key).where(AppSetting.key_prefix(STAGING_PREFIX))).all()
    for key in keys:
        discard_unpublished(key.removeprefix(STAGING_PREFIX), recovering=True, progress=progress)


def recover_import(attempt: JobAttempt) -> JobData:
    """服务启动时先处理旧代次暂存，再由作业管理器决定取消或重新排队。"""
    job = job_store.get_job(attempt.job_id)
    if job is None or job["type"] != "local_import" or job["attempt"] != attempt.number:
        raise ValueError("待恢复导入作业已变化")
    discard_comments(str(job["payload"]["import_id"]), attempt)
    return job_store.recover(attempt)


def stage_comments(context: JobContext, record: ImportRecord, report: CommentReport) -> ImportStage:
    """按原顺序分批写入弹幕与全文索引，场次、分段和任务留到最终事务。"""
    key = STAGING_PREFIX + record.id
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        _check_job(db, context.token, record.id)
        if db.get(AppSetting, key) is not None or get_import(record.id, db).session_id is not None:
            raise ValueError("该来源正在导入或已经发布")
        candidate = (
            max(
                db.exec(select(func.max(RecordingSession.id))).one() or 0,
                db.exec(select(func.max(Danmaku.session_id))).one() or 0,
            )
            + 1
        )
        stage = ImportStage(
            import_id=record.id,
            job_id=context.job_id,
            attempt=context.attempt,
            session_id=available_storage_id(db, candidate, record.locations, reserve=False),
            room_id=next_room_id(db),
        )
        db.add(AppSetting(key=key, value=stage.model_dump_json()))
    total = len(report.events)
    for first in range(0, total, _BATCH_SIZE):
        context.check_cancelled()
        values = [
            {
                "session_id": stage.session_id,
                "room_id": stage.room_id,
                "ts": record.created_at + timedelta(seconds=event.offset_s),
                "content": event.text,
                "user": event.user,
                "msg_type": event.msg_type,
                "value": event.value,
            }
            for event in report.events[first : first + _BATCH_SIZE]
        ]
        with get_session() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            _check_job(db, context.token, record.id)
            if db.get_one(AppSetting, key).value != stage.model_dump_json():
                raise ValueError("导入弹幕预留已变更")
            db.connection().execute(insert(Danmaku), values)
        current = first + len(values)
        context.report(85 + 13 * current // total, f"已暂存弹幕 {current}/{total}")
    return stage


def release_stage(db: Session, stage: ImportStage) -> None:
    """仅在发布事务中解除可见性限制，提交失败时仍可清理。"""
    marker = db.get_one(AppSetting, STAGING_PREFIX + stage.import_id)
    if marker.value != stage.model_dump_json():
        raise ValueError("导入预留已变更")
    _check_unpublished(db, stage)
    db.delete(marker)
    db.flush()
