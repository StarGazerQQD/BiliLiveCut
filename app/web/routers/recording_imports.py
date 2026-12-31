"""本地录播文件流式上传与预处理作业 API。"""

from __future__ import annotations

import asyncio
import shutil
from functools import partial as bind
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func
from sqlmodel import select

from app.core.config import settings
from app.core.execution import run_sync
from app.core.media_usage import media_upload_scope
from app.db.batches import key_batches
from app.db.entities import RawSegment, SegmentTask, TaskStatus, Transcript
from app.db.import_records import IMPORT_PREFIX, FileReceipt
from app.db.job_store import get_job, iter_active_jobs_in_session, jobs_by_id
from app.db.session import get_session
from app.pipeline.task_context import event_first_context
from app.recording.import_comments import MAX_COMMENT_BYTES
from app.recording.import_staging import discard_unpublished
from app.recording.import_uploads import CHUNK_BYTES, acknowledge, append_chunk, link_video, write_upload_piece
from app.recording.imports import (
    MAX_VIDEO_BYTES,
    ImportRecord,
    ImportRequest,
    create_import,
    get_import,
    import_directory,
    import_lock,
    list_imports,
    save_import,
    upload_path,
)
from app.web.contracts import (
    ImportJobAcceptedResponse,
    RecordingImportsListResponse,
    StatusResponse,
)
from app.web.services.background_jobs import web_job_manager
from app.web.services.review_workflow import review_actor

if TYPE_CHECKING:
    from sqlmodel import Session

    from app.jobs.contracts import JobData

router = APIRouter(prefix="/recording-imports")


def _owned(import_id: str, request: Request) -> ImportRecord:
    actor, role = review_actor(request)
    try:
        record = get_import(import_id)
    except (LookupError, ValueError) as exc:
        raise HTTPException(404, "导入记录不存在") from exc
    if role != "admin" and record.owner != actor:
        raise HTTPException(403, "无权操作此导入")
    return record


def _progress(db: Session, records: list[ImportRecord]) -> dict[int, dict[str, int]]:
    ids = {record.session_id for record in records if record.session_id is not None}
    analysis: dict[int, dict[str, int]] = {
        sid: {"total": 0, "done": 0, "failed": 0, "retrying": 0, "asr_unavailable": 0, "transcripts": 0} for sid in ids
    }
    pending = {
        TaskStatus.RECORDED,
        TaskStatus.QUEUED_FOR_TRANS,
        TaskStatus.TRANSCRIBING,
        TaskStatus.TRANSCRIBED,
        TaskStatus.QUEUED_FOR_ANALYSIS,
        TaskStatus.ANALYZING,
        TaskStatus.STALE,
        TaskStatus.TRANSIENT_FAILED,
    }
    for batch in key_batches(ids):
        tasks = db.exec(
            select(SegmentTask.session_id, SegmentTask.stage, SegmentTask.failed_stage, SegmentTask.context_json).where(
                SegmentTask.session_id.in_(batch)
            )
        )
        for task in tasks:
            progress = analysis[task.session_id]
            progress["total"] += 1
            if event_first_context(task.context_json).get("asr_evidence_state") in {"unavailable", "degraded"}:
                progress["asr_unavailable"] += 1
            if task.stage in {TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TRANSIENT_FAILED, TaskStatus.STALE}:
                if task.failed_stage in {TaskStatus.RENDERING, TaskStatus.PUBLISHING}:
                    progress["done"] += 1
                elif task.stage in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
                    progress["failed"] += 1
                else:
                    progress["retrying"] += 1
            elif task.stage not in pending:
                progress["done"] += 1
        transcripts = db.exec(
            select(RawSegment.session_id, func.count(Transcript.id))
            .join(Transcript, Transcript.segment_id == RawSegment.id)
            .where(RawSegment.session_id.in_(batch))
            .group_by(RawSegment.session_id)
        )
        for session_id, count in transcripts:
            analysis[session_id]["transcripts"] = count
    return analysis


@router.get("", response_model=RecordingImportsListResponse)
def get_imports(request: Request) -> dict[str, object]:
    """在同一快照内按可见清单批量读取作业和分析状态。"""
    actor, role = review_actor(request)
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        records = list_imports(db, owner=None if role == "admin" else actor)
        jobs = jobs_by_id(db, (record.job_id for record in records if record.job_id))
        analysis = _progress(db, records)
    return {
        "imports": [
            {
                **record.model_dump(mode="json"),
                "job": _checked_job(record, jobs.get(record.job_id) if record.job_id else None),
                "analysis": analysis.get(record.session_id),
            }
            for record in records
        ],
        "max_video_bytes": MAX_VIDEO_BYTES,
        "max_comment_bytes": MAX_COMMENT_BYTES,
        "engine": settings.asr_primary,
        "local_links": role == "admin" and getattr(request.state, "allow_desktop", False),
    }


@router.post("", status_code=201)
def post_import(body: ImportRequest, request: Request) -> ImportRecord:
    """创建声明，随后分别上传视频及可选弹幕。"""
    actor, role = review_actor(request)
    if body.hardlink and (role != "admin" or not getattr(request.state, "allow_desktop", False)):
        raise HTTPException(403, "仅本机管理员可以关联本地录播")
    try:
        return create_import(body, actor)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/{import_id}/files/{kind}")
async def put_file(
    import_id: str,
    kind: Literal["video", "comments"],
    request: Request,
    index: int = 0,
    offset: int | None = None,
    total: int | None = None,
    modified: int | None = None,
) -> ImportRecord:
    """限制真实读取字节数，流式落盘并在完整上传后原子替换。"""
    await asyncio.to_thread(_owned, import_id, request)
    async with media_upload_scope():
        return await _receive_file(import_id, kind, request, index, offset, total, modified)


async def _receive_file(
    import_id: str,
    kind: Literal["video", "comments"],
    request: Request,
    index: int,
    offset: int | None,
    total: int | None,
    modified: int | None,
) -> ImportRecord:
    lock = import_lock(import_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "该导入正在处理，请稍后重试")
    try:
        record = await asyncio.to_thread(_owned, import_id, request)
        key = f"{kind}_{index}" if index else kind
        if record.sealed or record.uploaded(key):
            raise HTTPException(409, "文件已上传或导入已开始")
        try:
            destination = upload_path(record, kind, index)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        # 分目录清理中途遇到占用时，只恢复当前声明的上传目录，不能重建离线存储根。
        try:
            await asyncio.to_thread(destination.parent.mkdir, exist_ok=True)
        except OSError as exc:
            raise HTTPException(409, "导入暂存目录不可用，请检查存储位置和权限") from exc
        limit = MAX_VIDEO_BYTES if kind == "video" else MAX_COMMENT_BYTES
        declared = request.headers.get("content-length")
        if record.hardlink and kind == "video":
            if review_actor(request)[1] != "admin" or not getattr(request.state, "allow_desktop", False):
                raise HTTPException(403, "仅本机管理员可以关联本地录播")
            if (
                offset is not None
                or total is None
                or modified is None
                or declared not in (None, "0")
                or "transfer-encoding" in request.headers
            ):
                raise HTTPException(400, "本机关联需要大小和修改时间且不接受上传内容")
            try:
                return await run_sync(bind(link_video, record, key, destination, total, modified))
            except (ValueError, OSError) as exc:
                raise HTTPException(
                    409, "请确认原片目录或存储根目录的 import-inbox 中只有一份匹配的同盘普通视频，且支持硬链接"
                ) from exc
        if offset is not None or total is not None or modified is not None:
            if (
                kind != "video"
                or offset is None
                or total is None
                or modified is None
                or not 0 <= offset < total <= limit
            ):
                raise HTTPException(400, "视频分片声明无效或超过大小限制")
            expected = min(CHUNK_BYTES, total - offset)
            if declared is not None and declared != str(expected):
                raise HTTPException(400, "视频分片长度无效")
            data = bytearray()
            async for piece in request.stream():
                if len(data) + len(piece) > expected:
                    raise HTTPException(413, "分片超过大小限制")
                data.extend(piece)
            try:
                return await run_sync(bind(append_chunk, record, key, destination, offset, total, modified, data))
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            except OSError as exc:
                raise HTTPException(507, "分片写入失败，请检查磁盘空间和权限") from exc
        if key in record.receipts:
            raise HTTPException(409, "该文件已有分片进度，请继续分片上传")
        if declared is not None:
            try:
                length = int(declared)
            except ValueError as exc:
                raise HTTPException(400, "Content-Length 无效") from exc
            if length <= 0 or length > limit:
                raise HTTPException(413, "文件为空或超过大小限制")
        partial = destination.with_suffix(destination.suffix + ".part")
        received = 0
        # 移除旧目录项再独占创建，避免截断旧链接指向的原件。
        await run_sync(bind(partial.unlink, missing_ok=True))
        stream = await run_sync(bind(partial.open, "xb"), cancel_result=lambda output: output.close())
        try:
            async for chunk in request.stream():
                if received + len(chunk) > limit:
                    raise HTTPException(413, "文件超过大小限制")
                for start in range(0, len(chunk), 1024 * 1024):
                    piece = chunk[start : start + 1024 * 1024]
                    try:
                        await run_sync(bind(write_upload_piece, stream, destination.parent, piece))
                    except OSError as exc:
                        raise HTTPException(507, "上传写入失败，请检查磁盘空间和权限") from exc
                    received += len(piece)
            if not received or (declared is not None and received != int(declared)):
                raise HTTPException(400, "上传内容为空或长度不完整")
        finally:
            await asyncio.to_thread(stream.close)
        await asyncio.to_thread(partial.replace, destination)
        return await run_sync(bind(acknowledge, import_id, key, FileReceipt(received=received, total=received)))
    finally:
        try:
            if "partial" in locals():
                await asyncio.to_thread(partial.unlink, missing_ok=True)
        finally:
            lock.release()


def _refresh_after_partial_discard(record: ImportRecord) -> None:
    """只撤销已确认缺失的文件和分片，保留仍被占用的上传回执。"""
    changed = False
    for key in record.files():
        uploaded = record.uploaded(key)
        if not uploaded and key not in record.receipts:
            continue
        kind, _, index = key.partition("_")
        path = upload_path(record, "video" if kind == "video" else "comments", int(index or 0))
        if not uploaded:
            path = path.with_suffix(path.suffix + ".part")
        try:
            path.lstat()
        except PermissionError:
            # 无法核实是否还存在，保留原记录供解除占用后重试。
            continue
        except FileNotFoundError:
            record.receipts.pop(key, None)
            if kind == "video":
                record.video_uploaded = False
            else:
                record.comments_uploaded = False
            changed = True
    if changed:
        record.sealed = False
        with get_session() as db:
            save_import(db, record)


@router.delete("/{import_id}", response_model=StatusResponse)
def discard_import(import_id: str, request: Request) -> dict[str, str]:
    """清理未登记场次的上传或失败导入，不删除已进入分析流程的媒体。"""
    _owned(import_id, request)
    lock = import_lock(import_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "该导入正在处理")
    try:
        record = _owned(import_id, request)
        job = get_job(record.job_id) if record.job_id else None
        if record.session_id is not None or (job and job["status"] in {"queued", "running", "cancelling"}):
            raise HTTPException(409, "已登记场次或活动作业不能清理")
        # 旧版可能在作业入队后、清单写回前中断。
        with get_session() as db:
            if any(
                active["type"] == "local_import"
                and (
                    active["payload"].get("import_id") == import_id
                    or active["dedup_key"] == f"local-import:{import_id}"
                )
                for active in iter_active_jobs_in_session(db)
            ):
                raise HTTPException(409, "已登记场次或活动作业不能清理")
        try:
            discard_unpublished(import_id)
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, "暂存弹幕归属无法核实，已保留文件和导入记录") from exc
        directories = [import_directory(import_id, record.locations)]
        if record.has_comments():
            directories.append(import_directory(import_id, record.locations, danmaku=True))
        try:
            for directory in dict.fromkeys(directories):
                if directory.exists():
                    shutil.rmtree(directory)
        except PermissionError as exc:
            _refresh_after_partial_discard(record)
            raise HTTPException(409, "暂存文件被占用或权限不足，请解除占用或检查权限后重试清理") from exc
        from app.db.entities import AppSetting
        from app.db.job_store import delete_job_record

        with get_session() as db:
            row = db.get(AppSetting, IMPORT_PREFIX + import_id)
            if row:
                db.delete(row)
            delete_job_record(db, record.job_id)
        return {"status": "deleted"}
    finally:
        lock.release()


def _seal(import_id: str) -> ImportRecord:
    with get_session() as db:
        record = get_import(import_id, db)
        if not record.uploads_complete():
            raise ValueError("请先完整上传视频和已选择的弹幕文件")
        record.sealed = True
        save_import(db, record)
    return record


def _existing_job(record: ImportRecord) -> JobData | None:
    return _checked_job(record, get_job(record.job_id) if record.job_id else None)


def _checked_job(record: ImportRecord, job: JobData | None) -> JobData | None:
    if job is not None and (
        job["id"] != record.job_id
        or job["type"] != "local_import"
        or job["payload"].get("import_id") != record.id
        or job["owner"] != record.owner
    ):
        raise HTTPException(409, "录播导入与作业不匹配")
    return job


def _published_import(import_id: str, request: Request) -> dict[str, object]:
    # 成功事务提交后清理上传副本仍需持锁，重复启动仅回读已经发布的同一场次。
    record = _owned(import_id, request)
    if record.sealed and record.session_id is not None:
        job = _existing_job(record)
        if (
            job is not None
            and job["status"] == "succeeded"
            and job["result"] is not None
            and job["result"].get("import_id") == import_id
            and job["result"].get("session_id") == record.session_id
        ):
            return {"job": job, "session_id": record.session_id}
    raise HTTPException(409, "该导入正在处理")


@router.post("/{import_id}/start", status_code=202, response_model=ImportJobAcceptedResponse)
async def start_import(import_id: str, request: Request) -> dict[str, object]:
    """启动预处理；重复请求复用现有作业或已登记的场次。"""
    await asyncio.to_thread(_owned, import_id, request)
    lock = import_lock(import_id)
    if not lock.acquire(blocking=False):
        return await asyncio.to_thread(_published_import, import_id, request)
    try:
        record = await asyncio.to_thread(_owned, import_id, request)
        if record.job_id:
            existing = await asyncio.to_thread(_existing_job, record)
            if existing is not None:
                if existing["status"] in {"failed", "cancelled"}:
                    try:
                        if not record.sealed and record.session_id is None:
                            await asyncio.to_thread(_seal, import_id)
                        await web_job_manager.start()
                        existing = await web_job_manager.retry(record.job_id, record.owner)
                    except ValueError as exc:
                        raise HTTPException(409, str(exc)) from exc
                return {"job": existing, "session_id": record.session_id}
        try:
            record = await asyncio.to_thread(_seal, import_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        job = await web_job_manager.enqueue(
            "local_import",
            {"import_id": import_id},
            label=f"导入录播：{record.title}",
            owner=record.owner,
            dedup_key=f"local-import:{import_id}",
        )
        return {"job": job, "session_id": record.session_id}
    finally:
        lock.release()
