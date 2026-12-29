"""上传队列与可插拔上传器。

合规设计(重要):

* **默认 manual**:不调用任何平台接口,只产出成品 + 待上传清单,**零封号风险**;
* **biliup 为可选、默认关闭**:由用户在 Web 后台显式开启(``settings_store``),
  且需自行配置上传命令(``BILIUP_UPLOAD_CMD``)与凭据,**风险自负**;
* 本模块不实现任何绕过平台安全策略、验证码或风控的逻辑。

上传前置校验:文件完整性、标题/简介合规、内容查重、投稿频率限制;
执行:失败重试、状态机、日志,全部记录在 ``upload_tasks``。
"""

from __future__ import annotations

import shlex
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from loguru import logger
from sqlalchemy import func, or_
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import select

from app.core import settings_store
from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.paths import resolve_storage_path
from app.core.process_control import ProcessCancelledError, run_cancellable
from app.core.runtime_settings import configured_task
from app.core.sanitize import safe_exception_summary, sanitize_diagnostic
from app.db.entities import (
    ClipStatus,
    FinalClip,
    UploadAttempt,
    UploadStatus,
    UploadTask,
    utcnow,
)
from app.db.session import get_session
from app.jobs.contracts import JobAttempt

if TYPE_CHECKING:
    from sqlmodel import Session


@dataclass(slots=True)
class PrecheckResult:
    """上传前置校验结果。

    :param ok: 是否通过全部校验。
    :param reasons: 未通过的原因列表。
    :param retry_at: 仅受频率限制时最早可重新预检的 UTC 时间。
    :param quota_limit: 计算等待时间时采用的每小时上限。
    """

    ok: bool
    reasons: list[str] = field(default_factory=list)
    retry_at: datetime | None = None
    quota_limit: int | None = None


@dataclass(slots=True)
class UploadResult:
    """一次上传执行的显式结果。

    :param success: 是否成功。
    :param remote_id: 平台返回的稿件号(若有)。
    :param message: 说明信息。
    """

    success: bool
    outcome: str
    remote_id: str | None = None
    message: str = ""
    request_may_have_been_sent: bool = False


@dataclass(frozen=True)
class RemoteUploadResult:
    """远端上传的结构化结果 (不可变)。

    明确区分:
    - 请求确定未发出
    - 请求可能已经发出 (timeout/reset/broken pipe)
    - 平台明确失败
    - 平台明确成功
    - 结果无法确认
    """

    outcome: str  # success / failed_permanent / failed_retryable / remote_result_unknown
    remote_id: str | None
    remote_url: str | None
    error_type: str | None
    error_message: str | None
    raw_metadata: dict[str, Any] = field(default_factory=dict)
    request_may_have_been_sent: bool = False


# --------------------------------------------------------------------------- #
# 前置校验
# --------------------------------------------------------------------------- #
def precheck_clip(clip_id: int) -> PrecheckResult:
    """对成品切片做上传前置校验。

    校验项:文件存在且非空、标题/简介存在且不超长、内容未重复上传、未超投稿频率。

    :param clip_id: ``final_clips`` 主键。
    :returns: :class:`PrecheckResult`。
    """
    reasons: list[str] = []
    with get_session() as db:
        clip = db.get(FinalClip, clip_id)
        if clip is None:
            return PrecheckResult(ok=False, reasons=["切片不存在"])
        file_path = clip.file_path
        title = clip.title or ""
        desc = clip.description or ""
        content_hash = clip.content_hash

    # 1) 文件完整性
    try:
        p = resolve_storage_path(file_path)
        if not p.is_file() or p.stat().st_size == 0:
            reasons.append("成品文件缺失或为空")
    except (ValueError, OSError) as exc:
        reasons.append(f"成品文件不可访问：{safe_exception_summary(exc)}")

    # 2) 标题/简介合规
    if not title.strip():
        reasons.append("标题为空")
    elif len(title) > settings.title_max_len:
        reasons.append(f"标题超长(>{settings.title_max_len})")
    if not desc.strip():
        reasons.append("简介为空")
    elif len(desc) > settings.desc_max_len:
        reasons.append(f"简介超长(>{settings.desc_max_len})")

    # 3) 内容查重:相同内容指纹且已有成功上传
    if content_hash and _hash_already_uploaded(content_hash, exclude_clip_id=clip_id):
        reasons.append("相同内容已成功上传(查重命中)")

    # 4) 投稿频率限制
    limit = settings.upload_max_per_hour
    retry_at = _quota_retry_at(limit)
    if retry_at is not None:
        if reasons:
            retry_at = None
        reasons.append(f"超过投稿频率上限(每小时 {limit})")

    return PrecheckResult(
        ok=not reasons, reasons=reasons, retry_at=retry_at, quota_limit=limit if retry_at is not None else None
    )


def confirmed_upload() -> ColumnElement[bool]:
    """关联成片后只统计已确认的投稿，同一成片有平台回执时不再计入手动导出。"""
    remote = aliased(UploadTask)
    sent = (
        select(remote.id)
        .where(remote.clip_id == UploadTask.clip_id, remote.uploader != "manual", remote.status == UploadStatus.SUCCESS)
        .exists()
    )
    return (UploadTask.status == UploadStatus.SUCCESS) & or_(
        UploadTask.uploader != "manual", (FinalClip.status == ClipStatus.PUBLISHED) & ~sent
    )


def _hash_already_uploaded(content_hash: str, exclude_clip_id: int) -> bool:
    """判断某内容指纹是否已有成功上传记录。

    :param content_hash: 内容指纹。
    :param exclude_clip_id: 排除的切片 id(自身)。
    :returns: 已上传返回 ``True``。
    """
    with get_session() as db:
        match = db.exec(
            select(UploadTask.id)
            .join(FinalClip, FinalClip.id == UploadTask.clip_id)
            .where(FinalClip.content_hash == content_hash, FinalClip.id != exclude_clip_id, confirmed_upload())
            .limit(1)
        ).first()
    return match is not None


def _quota_retry_at(limit: int) -> datetime | None:
    """上限下调后可能已有超额投稿，以最近第 limit 条确认记录离开窗口为准。"""
    with get_session() as db:
        boundary = db.exec(
            select(UploadTask.updated_at)
            .outerjoin(FinalClip, FinalClip.id == UploadTask.clip_id)
            .where(confirmed_upload(), UploadTask.updated_at >= utcnow() - timedelta(hours=1))
            .order_by(UploadTask.updated_at.desc())
            .offset(limit - 1)
            .limit(1)
        ).first()
    if boundary is None:
        return None
    if boundary.tzinfo is None:
        boundary = boundary.replace(tzinfo=UTC)
    # 统计条件包含左端点，恰满一小时仍计入上限。
    return boundary + timedelta(hours=1, microseconds=1)


def _recent_success_count(hours: int) -> int:
    """统计最近一段时间内成功上传的任务数(用于频控)。

    :param hours: 时间窗口(小时)。
    :returns: 成功任务数。
    """
    since = utcnow() - timedelta(hours=hours)
    with get_session() as db:
        return db.exec(
            select(func.count(UploadTask.id))
            .outerjoin(FinalClip, FinalClip.id == UploadTask.clip_id)
            .where(confirmed_upload(), UploadTask.updated_at >= since)
        ).one()


# --------------------------------------------------------------------------- #
# 上传器
# --------------------------------------------------------------------------- #
class Uploader(ABC):
    """上传器抽象接口。任何实现都接收一个 clip 字典并返回 :class:`UploadResult`。"""

    name: str = "base"

    @abstractmethod
    def upload(self, clip: dict) -> UploadResult:
        """执行上传。

        :param clip: 含 ``file_path`` / ``title`` / ``description`` 等键的字典。
        :returns: :class:`UploadResult`。
        """
        raise NotImplementedError


class ManualUploader(Uploader):
    """手动上传器(默认,零风险)。

    V0.1.12.7: 不调用任何平台接口,只确保成品与元数据已就绪(导出待上传清单)。
    明确区分 "已导出" (manual_export_ready) 和 "已发布" (published)。
    """

    name = "manual"

    def upload(self, clip: dict) -> UploadResult:
        """导出清单并标记为就绪。

        V0.1.12.7: 返回 success=False 以区分自动上传真正的成功。
        状态通过 UploadTask.status = MANUAL_EXPORT_READY 区分。
        只有用户在后台确认后才标记 PUBLISHED。

        :param clip: 切片字典。
        :returns: 手动导出就绪，不生成平台稿件号。
        """
        from app.publishing.copywriter import export_manifest

        export_manifest(clip["id"])
        msg = "manual 模式:已导出待上传清单,请在 B 站官方渠道手动投稿(未调用任何平台接口)。"
        logger.info("[manual] clip={} {}", clip["id"], msg)
        return UploadResult(success=False, outcome=UploadStatus.MANUAL_EXPORT_READY, message=msg)


class BiliupUploader(Uploader):
    """biliup 上传器(社区方案,默认关闭,风险自负)。

    仅当用户在 Web 后台开启开关、并配置了 ``BILIUP_UPLOAD_CMD`` 时才会真正执行;
    否则以清晰提示安全失败。本类不内置任何凭据处理或风控绕过逻辑。
    """

    name = "biliup"

    def upload(self, clip: dict) -> UploadResult:
        """通过用户配置的命令模板执行 biliup 上传。

        :param clip: 切片字典。
        :returns: :class:`UploadResult`。
        """
        logger.warning(
            "[biliup] 合规提示:biliup 使用你自己的登录态走网页投稿端点,"
            "可能违反平台条款并触发风控/封号,风险自负。clip={}",
            clip["id"],
        )
        template = settings.biliup_upload_cmd.strip()
        if not template:
            return UploadResult(
                success=False,
                message="未配置 BILIUP_UPLOAD_CMD,biliup 上传未执行(合规风险自负)。",
                outcome="failed_permanent",
            )

        # 先解析模板，再按参数替换值；文件名和正文中的引号不参与命令解析。
        try:
            from string import Formatter

            lexer = shlex.shlex(template, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            lexer.escape = ""  # 保留 Windows 路径中的反斜杠。
            values = {
                "file": str(resolve_storage_path(str(clip["file_path"]))),
                "title": clip.get("title") or "",
                "desc": clip.get("description") or "",
                "config": settings.biliup_config,
            }
            for _, field_name, format_spec, conversion in Formatter().parse(template):
                if field_name is not None and (field_name not in values or format_spec or conversion):
                    raise ValueError("仅支持 file/title/desc/config 占位符")
            args = [part.format(**values) for part in lexer]
            if not args or not args[0]:
                raise ValueError("缺少可执行文件")
        except (ValueError, KeyError, IndexError) as exc:
            return UploadResult(False, message=f"BILIUP_UPLOAD_CMD 模板无效: {exc}", outcome="failed_permanent")
        try:
            proc = run_cancellable(args, capture_output=True, timeout=1800, shell=False, governed=False)
        except ProcessCancelledError as exc:
            # 服务停止时命令可能已经把稿件发送到平台，不能按普通媒体任务重新排队。
            return UploadResult(
                success=False,
                message=f"biliup 命令中断，请核对平台结果。{safe_exception_summary(exc)}",
                outcome="remote_result_unknown",
                request_may_have_been_sent=True,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            classified = classify_upload_error(exc)
            return UploadResult(
                success=False,
                message=f"biliup 命令执行异常: {safe_exception_summary(exc)}",
                outcome=classified.outcome,
                request_may_have_been_sent=classified.request_may_have_been_sent,
            )

        out = (proc.stdout or b"").decode("utf-8", errors="ignore")
        err = (proc.stderr or b"").decode("utf-8", errors="ignore")
        if proc.returncode != 0:
            return UploadResult(
                success=False,
                message=f"biliup 失败(code={proc.returncode}): {sanitize_diagnostic(err, limit=len(err))[-800:]}",
                outcome="remote_result_unknown",
                request_may_have_been_sent=True,
            )
        # 尽力从输出解析稿件号(BV 号)。
        remote_id = _parse_bv(out) or _parse_bv(err)
        if remote_id is None:
            return UploadResult(
                False,
                message="上传命令结束但未返回稿件号，请核对平台结果",
                outcome="remote_result_unknown",
                request_may_have_been_sent=True,
            )
        return UploadResult(success=True, remote_id=remote_id, message="biliup 上传完成。", outcome="success")


def _parse_bv(text: str) -> str | None:
    """从文本中尽力提取 BV 号。

    :param text: 命令输出文本。
    :returns: BV 号或 ``None``。
    """
    import re

    m = re.search(r"BV[0-9A-Za-z]{8,}", text)
    return m.group(0) if m else None


def get_uploader() -> Uploader:
    """按运行时开关选择上传器。

    biliup 开关开启时返回 :class:`BiliupUploader`,否则返回 :class:`ManualUploader`。

    :returns: 上传器实例。
    """
    if settings_store.biliup_enabled():
        return BiliupUploader()
    return ManualUploader()


# --------------------------------------------------------------------------- #
# 队列
# --------------------------------------------------------------------------- #
@media_reference_scope()
def enqueue_upload(clip_id: int) -> UploadTask:
    """对一个成品切片做前置校验并创建上传任务 (V0.1.12.7: IntegrityError 幂等)。

    校验未通过时仍创建任务但状态为 ``skipped`` 并记录原因,便于在后台查看。
    并发冲突时返回已有任务。

    :param clip_id: ``final_clips`` 主键。
    :returns: 创建的 :class:`UploadTask`。
    """
    import json

    from sqlalchemy.exc import IntegrityError

    pre = precheck_clip(clip_id)
    uploader_name = "biliup" if settings_store.biliup_enabled() else "manual"
    status = UploadStatus.QUEUED if pre.ok else UploadStatus.SKIPPED
    task = UploadTask(
        clip_id=clip_id,
        uploader=uploader_name,
        status=status,
        precheck_json=json.dumps({"ok": pre.ok, "reasons": pre.reasons}, ensure_ascii=False),
        last_error=None if pre.ok else ";".join(pre.reasons),
    )
    with get_session() as db:
        db.add(task)
        try:
            db.flush()
            db.refresh(task)
            tid = task.id
        except IntegrityError:
            # 并发冲突: 已有同 clip+uploader 的上传任务
            db.rollback()
            logger.info("idempotency_conflict_resolved: clip={} 上传任务已被并发创建", clip_id)
            # 重新查询已有任务
            existing = db.exec(
                select(UploadTask).where(
                    UploadTask.clip_id == clip_id,
                    UploadTask.uploader == uploader_name,
                )
            ).first()
            if existing:
                return _resume_skipped_upload(existing.id)
            # 极小概率: 冲突后仍查不到, 重试一次
            db.add(task)
            db.flush()
            db.refresh(task)
            tid = task.id

    if pre.ok:
        logger.info("上传任务入队 task={} clip={} uploader={}", tid, clip_id, uploader_name)
    else:
        logger.warning("上传预检未通过 clip={} 原因={}", clip_id, pre.reasons)
    return task


def _upload_view(db: Session, task: UploadTask) -> UploadTask:
    """按同一事务的确认记录解释旧版清单，不改写历史任务。"""
    if task.uploader == "manual" and task.status == UploadStatus.SUCCESS:
        confirmed = db.exec(
            select(UploadTask.id).join(FinalClip).where(UploadTask.id == task.id, confirmed_upload())
        ).first()
        if confirmed is None:
            db.expunge(task)
            task.status, task.remote_id = UploadStatus.MANUAL_EXPORT_READY, None
    return task


def _resume_skipped_upload(task_id: int, *, ended_slot: UploadTask | None = None) -> UploadTask:
    """重新预检跳过任务。仅明确的新投稿可复用同一代次已结束的预约。"""
    import json

    from sqlalchemy import text

    from app.db.entities import UploadAttempt
    from app.publishing.state_machine import (
        BLOCKING_ATTEMPT_STATUSES,
        begin_publish_write_transaction,
        released_schedule,
    )

    with get_session() as db:
        begin_publish_write_transaction(db)
        task = db.get(UploadTask, task_id)
        if task is None:
            raise ValueError(f"上传任务不存在: id={task_id}")
        reuse_slot = (
            ended_slot is not None
            and task.status == ended_slot.status
            and task.uploader == "biliup"
            and task.publish_generation == ended_slot.publish_generation
            and task.updated_at == ended_slot.updated_at
            and released_schedule(db, task)
        )
        if (task.status != UploadStatus.SKIPPED and not reuse_slot) or task.claimed_by or task.remote_id:
            return _upload_view(db, task)
        if reuse_slot:
            from app.pipeline.rejection import publication_protected
            from app.publishing.journal import read_pending_entries

            clip = db.get(FinalClip, task.clip_id)
            if (
                clip is None
                or clip.status in {ClipStatus.PUBLISHED, ClipStatus.REJECTED}
                or publication_protected(db, clip)
            ):
                return task
            if any(
                e.get("clip_id") == task.clip_id or e.get("upload_task_id") == task.id for e in read_pending_entries()
            ):
                return task
        blocked = db.exec(
            select(UploadAttempt.id).where(
                UploadAttempt.clip_id == task.clip_id,
                UploadAttempt.status.in_(sorted(BLOCKING_ATTEMPT_STATUSES)),
            )
        ).first()
        if blocked is not None:
            return task
        pre = precheck_clip(task.clip_id)
        task.precheck_json = json.dumps({"ok": pre.ok, "reasons": pre.reasons}, ensure_ascii=False)
        task.last_error = None if pre.ok else ";".join(pre.reasons)
        db.add(task)
        db.flush()
        if pre.ok and reuse_slot:
            task.scheduled_at = None
            task.status = UploadStatus.QUEUED
            task.updated_at = utcnow()
        elif pre.ok:
            db.exec(
                text(
                    "UPDATE upload_tasks SET status='queued' WHERE id=:id AND status='skipped' "
                    "AND (claimed_by IS NULL OR claimed_by='') AND remote_id IS NULL"
                ),
                params={"id": task_id},
            )
            db.refresh(task)
        return task


@configured_task
def process_upload_task(
    task_id: int, *, job_attempt: JobAttempt | None = None, explicit_retry: bool = False
) -> UploadTask:
    """复用持久化尝试记录；只有确定未发送的错误允许有限重试。"""
    from uuid import uuid4

    from app.pipeline.workers.publish import (
        commit_publish_result,
        execute_remote_upload,
        prepare_upload_attempt,
    )
    from app.publishing.execution import active_upload
    from app.publishing.state_machine import (
        begin_publish_write_transaction,
        is_claimable_upload_task,
        load_publish_upload,
        transition_upload_task,
    )

    _resume_skipped_upload(task_id)
    with get_session() as db:
        begin_publish_write_transaction(db)
        clip, task = load_publish_upload(db, task_id)
        if task is None:
            raise ValueError(f"上传任务不存在: id={task_id}")
        retry_generation = (
            task.publish_generation
            if explicit_retry and task.status == "failed_permanent" and not task.remote_id
            else None
        )
        if not is_claimable_upload_task(task, retry_generation=retry_generation):
            if job_attempt is not None and task.status in {UploadStatus.SUCCESS, UploadStatus.MANUAL_EXPORT_READY}:
                from app.publishing.job_recovery import bind_upload_job

                previous = db.exec(
                    select(UploadAttempt).where(
                        UploadAttempt.upload_task_id == task_id,
                        UploadAttempt.publish_generation == task.publish_generation,
                        UploadAttempt.status == UploadStatus.SUCCESS,
                    )
                ).first()
                bind_upload_job(db, job_attempt, task, previous)
            return _upload_view(db, task)
        if clip is None:
            if job_attempt is not None:
                from app.db.job_store import require_running

                require_running(db, job_attempt)
            task.status = UploadStatus.FAILED
            task.claimed_by = None
            task.remote_id = None
            task.last_error = "切片不存在"
            task.updated_at = utcnow()
            db.add(task)
            return task
        payload = {"id": clip.id, "file_path": clip.file_path, "title": clip.title, "description": clip.description}
        manual = task.uploader == "manual"
    if manual:
        from app.db.job_store import active_flash
        from app.pipeline.workers.publish import _atomic_claim_upload_task

        # 本地清单写入很短且可幂等重做；同事务领取和完成，进程退出自动回滚。
        with get_session() as db:
            begin_publish_write_transaction(db)
            if active_flash(db, clip.candidate_id, own_attempt=job_attempt):
                raise ValueError("成片仍有闪切投稿作业，请等待作业结束")
            claimed = _atomic_claim_upload_task(db, task_id, f"manual-{uuid4().hex}", retry_generation=retry_generation)
            current = db.get(UploadTask, task_id)
            assert current is not None
            if claimed is None:
                return current
            if job_attempt is not None:
                from app.publishing.job_recovery import bind_upload_job

                db.refresh(current)
                bind_upload_job(db, job_attempt, current, None)
            result = ManualUploader().upload(payload)
            transition_upload_task(current, result.outcome)
            db.add(current)
            return current
    worker_id = f"upload-{uuid4().hex}"
    with active_upload(worker_id):
        for _ in range(settings.upload_max_retries + 1):
            prepared = prepare_upload_attempt(
                task_id, worker_id, job_attempt=job_attempt, retry_generation=retry_generation
            )
            retry_generation = None
            if not prepared.get("ready"):
                break
            token, generation = prepared["attempt_token"], prepared["publish_generation"]
            result = (
                {"outcome": "success", "remote_id": prepared.get("remote_id")}
                if prepared.get("already_success")
                else execute_remote_upload(token, job_attempt=job_attempt)
            )
            commit_publish_result(token, generation, result)
            if result.get("outcome") != "failed_retryable" or result.get("request_may_have_been_sent", False):
                break
    with get_session() as db:
        task = db.get(UploadTask, task_id)
        if task is None:
            raise ValueError(f"上传任务不存在: id={task_id}")
        return task


@configured_task
def enqueue_and_upload(
    clip_id: int, *, job_attempt: JobAttempt | None = None, new_submission: bool = False
) -> UploadTask:
    """入队并立即执行上传(便于自动链路与 CLI 复用)。

    :param clip_id: 成品切片 id。
    :returns: 上传任务。
    """
    task = enqueue_upload(clip_id)
    if new_submission and task.id is not None and task.scheduled_at is not None:
        task = _resume_skipped_upload(task.id, ended_slot=task)
    if task.id is not None and (task.status == UploadStatus.QUEUED or job_attempt is not None):
        return process_upload_task(task.id, job_attempt=job_attempt)
    return task


# ── 远程异常分类 ────────────────────────────────────────


def classify_upload_error(exc: Exception) -> RemoteUploadResult:
    """将上传过程中的异常分类为结构化结果。

    安全原则: 只有能明确证明请求未到达平台时, 才允许自动重试。

    以下情况视为"可能已经发出"或结果不确定:
    - timeout
    - connection reset
    - broken pipe
    - EOF
    - TLS 中断
    - 响应解析失败
    - 平台响应语义不明确

    禁止只检查错误字符串是否包含 "timeout"。

    :param exc: 上传过程中捕获的异常。
    :returns: RemoteUploadResult, outcome 可能为 remote_result_unknown。
    """
    import re

    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, ConnectionResetError, BrokenPipeError)):
        return RemoteUploadResult(
            outcome="remote_result_unknown",
            remote_id=None,
            remote_url=None,
            error_type="request_may_have_been_sent",
            error_message=str(exc),
            request_may_have_been_sent=True,
        )
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return RemoteUploadResult(
            outcome="failed_permanent",
            remote_id=None,
            remote_url=None,
            error_type="auth_or_config",
            error_message=str(exc),
            request_may_have_been_sent=False,
        )
    msg = str(exc).lower()

    # 确定请求未发出的情况 (安全重试)
    safe_retry_patterns = [
        r"dns.*fail",
        r"name or service not known",
        r"nodename nor servname",
        r"connection refused",
        r"errno 111",
    ]
    for pat in safe_retry_patterns:
        if re.search(pat, msg):
            return RemoteUploadResult(
                outcome="failed_retryable",
                remote_id=None,
                remote_url=None,
                error_type="connection_before_request",
                error_message=str(exc),
                request_may_have_been_sent=False,
            )

    # 结果不确定的情况 (禁止自动重试)
    uncertain_patterns = [
        r"time.?out",
        r"timed out",
        r"connection reset",
        r"broken pipe",
        r"eof",
        r"tls",
        r"ssl",
        r"unexpected eof",
        r"incomplete",
        r"parse.*fail",
        r"json.*decode",
    ]
    for pat in uncertain_patterns:
        if re.search(pat, msg):
            return RemoteUploadResult(
                outcome="remote_result_unknown",
                remote_id=None,
                remote_url=None,
                error_type="request_may_have_been_sent",
                error_message=str(exc),
                request_may_have_been_sent=True,
            )

    # 其他 — 检查是否是明确的权限/配置错误
    if any(kw in msg for kw in ("permission", "unauthorized", "forbidden", "config")):
        return RemoteUploadResult(
            outcome="failed_permanent",
            remote_id=None,
            remote_url=None,
            error_type="auth_or_config",
            error_message=str(exc),
        )

    # 默认保守: 不确定
    return RemoteUploadResult(
        outcome="remote_result_unknown",
        remote_id=None,
        remote_url=None,
        error_type="unclassified",
        error_message=str(exc),
        request_may_have_been_sent=True,
    )
