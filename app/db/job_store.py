# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from heapq import nlargest
from threading import Lock
from weakref import WeakKeyDictionary

from loguru import logger
from pydantic import JsonValue
from sqlalchemy import Integer, exists, func, literal_column
from sqlalchemy.engine import Engine
from sqlmodel import Session, col, select

from app.core.file_locks import acquire_file_lock
from app.core.media_usage import media_reference_scope
from app.core.sanitize import sanitize_diagnostic
from app.db.batches import key_batches
from app.db.entities import AppSetting, FinalClip, HighlightCandidate, HighlightEvent, WebJobRecord
from app.db.session import get_session
from app.db.sqlite_path import is_file_uri, sqlite_file
from app.jobs.contracts import (
    ACTIVE,
    CANDIDATE_JOBS,
    TERMINAL,
    ExportWindow,
    JobAttempt,
    JobData,
    JobSuperseded,
    decode_job,
    now_iso,
    validate_job,
)

_PREFIX = "web_job:"
_ACTIVE_TUPLE = tuple(sorted(ACTIVE))

_memory_owners: WeakKeyDictionary[Engine, Lock] = WeakKeyDictionary()
_memory_owners_lock = Lock()


def acquire_execution() -> Callable[[], None]:
    """非阻塞取得数据库级执行所有权；持有到处理器确认退出，不删除锁文件。"""
    from app.db.session import engine

    if engine.url.get_backend_name() != "sqlite":
        raise RuntimeError("Web 作业执行锁当前仅支持 SQLite")
    database = sqlite_file(engine.url)
    if database is None:
        if is_file_uri(engine.url):
            raise RuntimeError("Web 作业执行锁不支持共享内存 URI，请使用普通 SQLite 文件数据库")
        with _memory_owners_lock:
            owner = _memory_owners.setdefault(engine, Lock())
        if not owner.acquire(blocking=False):
            raise RuntimeError("当前数据库已有 Web 作业执行实例，不能重复启动或恢复作业")
        return owner.release
    path = database.resolve()
    try:
        return acquire_file_lock(str(path) + ".web-jobs.lock", timeout=0.0)
    except TimeoutError:
        raise RuntimeError("当前数据库已有 Web 作业执行实例，不能重复启动或恢复作业") from None


def _lock(db: Session) -> None:
    db.connection().exec_driver_sql("BEGIN IMMEDIATE")


def _lookup(db: Session, job_id: str) -> JobData | None:
    record = db.get(WebJobRecord, job_id)
    if record is not None:
        return decode_job(record.payload_json)
    legacy = db.get(AppSetting, f"{_PREFIX}{job_id}")
    return decode_job(legacy.value) if legacy is not None else None


def jobs_by_id(db: Session, ids: Iterable[str]) -> dict[str, JobData]:
    """批量读取指定作业，只有尚未迁移的编号才读取旧记录。"""
    jobs: dict[str, JobData] = {}
    for batch in key_batches(ids):
        rows = db.exec(select(WebJobRecord.job_id, WebJobRecord.payload_json).where(WebJobRecord.job_id.in_(batch)))
        jobs.update((key, decode_job(raw)) for key, raw in rows)
        missing = [_PREFIX + key for key in batch if key not in jobs]
        if missing:
            legacy = db.exec(select(AppSetting.key, AppSetting.value).where(AppSetting.key.in_(missing)))
            jobs.update((key.removeprefix(_PREFIX), decode_job(raw)) for key, raw in legacy)
    return jobs


def _read(db: Session, job_id: str) -> JobData:
    job = _lookup(db, job_id)
    if job is None:
        raise ValueError("作业不存在")
    return job


def _write(db: Session, job: JobData) -> None:
    job["updated_at"] = now_iso()
    validate_job(job)
    encoded = json.dumps(job, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    job_id = job["id"]
    record = db.get(WebJobRecord, job_id)
    if record is None:
        record = WebJobRecord(
            job_id=job_id,
            owner=job["owner"],
            job_type=job["type"],
            status=job["status"],
            dedup_key=job["dedup_key"] or "",
            attempt=job["attempt"],
            updated_at=job["updated_at"],
            payload_json=encoded,
        )
    else:
        record.owner = job["owner"]
        record.job_type = job["type"]
        record.status = job["status"]
        record.dedup_key = job["dedup_key"] or ""
        record.attempt = job["attempt"]
        record.updated_at = job["updated_at"]
        record.payload_json = encoded
    db.add(record)
    legacy = db.get(AppSetting, f"{_PREFIX}{job_id}")
    if legacy is not None:
        db.delete(legacy)
    db.flush()


def _archive_export_window(db: Session, job: JobData) -> None:
    """与新代次入队共用事务，旧执行的时间不能延长到下一次手动重试。"""
    interrupted = now_iso() if job["status"] == "running" else None
    if window := ExportWindow.from_job(job, interrupted_at=interrupted):
        db.add(AppSetting(key=window.key, value=window.model_dump_json()))


def delete_job_record(db: Session, job_id: str | None) -> None:
    """在同一事务内清理独立关系表及可能残留的旧键值记录。"""
    if not job_id:
        return
    record = db.get(WebJobRecord, job_id)
    if record is not None:
        db.delete(record)
    legacy = db.get(AppSetting, f"{_PREFIX}{job_id}")
    if legacy is not None:
        db.delete(legacy)


def iter_active_jobs_in_session(db: Session) -> Iterator[JobData]:
    """在当前数据库会话中按状态索引读取全部活动作业。"""
    seen: set[str] = set()
    for payload_json in db.exec(
        select(WebJobRecord.payload_json).where(col(WebJobRecord.status).in_(_ACTIVE_TUPLE))
    ).all():
        job = decode_job(payload_json)
        seen.add(job["id"])
        if job["status"] in ACTIVE:
            yield job
    for row in db.exec(select(AppSetting).where(AppSetting.key_prefix(_PREFIX))).all():
        job = decode_job(row.value)
        if job["id"] not in seen and job["status"] in ACTIVE:
            yield job


def has_blocking_active_jobs(
    db: Session, maintenance: JobAttempt | None = None, *, on_terminal: Callable[[JobData], None] | None = None
) -> bool:
    """检查是否存在活动或损坏的 Web 作业（供原片自动清理快照安全拦截使用）。"""
    authorized = maintenance is None
    for row in db.exec(select(WebJobRecord).execution_options(yield_per=128)):
        try:
            payload = decode_job(row.payload_json)
        except ValueError:
            logger.warning("原片清理暂停：Web 作业记录损坏 job_id={}。", row.job_id)
            return True
        if (row.job_id, row.job_type, row.status, row.attempt) != (
            payload["id"],
            payload["type"],
            payload["status"],
            payload["attempt"],
        ):
            return True
        if (
            maintenance is not None
            and row.job_id == maintenance.job_id
            and row.attempt == maintenance.number
            and row.job_type == "disk_maintenance"
            and row.status == "running"
        ):
            authorized = True
        elif row.status in ACTIVE:
            return True
        elif on_terminal is not None:
            on_terminal(payload)
    if not authorized:
        return True
    for legacy in db.exec(select(AppSetting).where(AppSetting.key_prefix(_PREFIX)).execution_options(yield_per=128)):
        try:
            payload = decode_job(legacy.value)
        except ValueError:
            logger.warning("原片清理暂停：Web 作业记录损坏 key={}。", legacy.key)
            return True
        if payload["status"] in ACTIVE or legacy.key != _PREFIX + payload["id"]:
            return True
        if on_terminal is not None:
            on_terminal(payload)
    return False


def _require(db: Session, attempt: JobAttempt, states: frozenset[str]) -> JobData:
    job = _read(db, attempt.job_id)
    if job["attempt"] != attempt.number or job["status"] not in states:
        raise JobSuperseded(f"作业状态或执行代次已改变: job={attempt.job_id} attempt={attempt.number}")
    return job


def _authorize(job: JobData, actor: str, is_admin: bool) -> None:
    if not is_admin and job["owner"] != actor:
        raise PermissionError("无权操作其他用户的作业")


_STALE_CANDIDATE = "候选身份缺失或已改变，请重新审核后提交"


class JobConflict(ValueError):
    """提交时业务对象已变化，调用方需重新读取当前状态。"""


def require_candidate_identity(db: Session, candidate_id: int) -> str:
    """在读取候选和审核决定的同一事务内固定待登记对象。"""
    identity = _candidate_identity(db, candidate_id)
    if identity is None:
        raise JobConflict(_STALE_CANDIDATE)
    return identity


def _candidate_identity(db: Session, candidate_id: JsonValue) -> str | None:
    if type(candidate_id) is not int:
        return None
    candidate = db.get(HighlightCandidate, candidate_id)
    event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
    if candidate is None or event is None or candidate.session_id != event.session_id:
        return None
    # 不纳入审核决定等可变字段，避免正常审批使自身的作业失效。
    key = (
        candidate.id,
        candidate.session_id,
        candidate.dedup_hash,
        candidate.created_at.isoformat(),
        event.id,
        event.segment_id,
        event.created_at.isoformat(),
    )
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def _candidate_matches(db: Session, job: JobData) -> bool:
    if job["type"] not in CANDIDATE_JOBS:
        return True
    saved = job["payload"].get("candidate_identity")
    return saved is not None and saved == _candidate_identity(db, job["payload"]["candidate_id"])


def active_flash_candidates(db: Session, *, own_attempt: JobAttempt | None = None) -> set[int]:
    """在同一事务内批量取得闪切保留的候选，仅放行正在执行的本代作业。"""
    reserved: set[int] = set()
    for job in iter_active_jobs_in_session(db):
        if job["type"] != "flash_publish":
            continue
        if (
            own_attempt is not None
            and job["status"] == "running"
            and (job["id"], job["attempt"]) == (own_attempt.job_id, own_attempt.number)
        ):
            continue
        cid = job["payload"]["candidate_id"]
        assert type(cid) is int
        reserved.add(cid)
    return reserved


def active_flash(db: Session, candidate_id: int, *, own_attempt: JobAttempt | None = None) -> bool:
    """从闪切作业登记到退出期间阻止同一候选的其他投稿操作。"""
    return candidate_id in active_flash_candidates(db, own_attempt=own_attempt)


def has_confirmed_flash(db: Session, candidate_id: int) -> bool:
    """审核撤销历史有长度上限，另按实际成片和原作业身份核实闪切，防止编号复用。"""
    clips = {str(cid) for cid in db.exec(select(FinalClip.id).where(FinalClip.candidate_id == candidate_id))}
    if not clips:
        return False
    prefix = "flash:confirmed:v1:"
    for key, value in db.exec(select(AppSetting.key, AppSetting.value).where(AppSetting.key_prefix(prefix))):
        if value.partition(":")[0] not in clips:
            continue
        job_id, _, number = key.removeprefix(prefix).rpartition(":")
        job = _lookup(db, job_id)
        if (
            job is not None
            and job["type"] == "flash_publish"
            and job["payload"]["candidate_id"] == candidate_id
            and number.isdecimal()
            and 0 < int(number) <= job["attempt"]
            and _candidate_matches(db, job)
        ):
            return True
    return False


def check_flash_conflict(db: Session, job: JobData) -> None:
    """跨用户互斥闪切与其他出片请求，同一请求的幂等登记优先。"""
    if job["type"] not in CANDIDATE_JOBS:
        return
    cid = job["payload"]["candidate_id"]
    if job["type"] == "candidate_render" and type(cid) is int and has_confirmed_flash(db, cid):
        raise JobConflict("闪切已生成成片，请查看已有成片或明确选择重新剪辑")
    for other in iter_active_jobs_in_session(db):
        if (
            other["type"] in CANDIDATE_JOBS
            and "flash_publish" in (job["type"], other["type"])
            and other["payload"]["candidate_id"] == job["payload"]["candidate_id"]
            and (other["id"], other["attempt"]) != (job["id"], job["attempt"])
        ):
            raise JobConflict("闪切与其他出片作业不能同时执行，请等待当前作业结束")


def check_approval_target(db: Session, attempt: JobAttempt, candidate_id: int) -> None:
    """审批前核对候选身份，取消中的同代作业仍由流水线收尾。"""
    job = _require(db, attempt, frozenset({"running", "cancelling"}))
    if (
        job["type"] != "candidate_render"
        or job["payload"]["candidate_id"] != candidate_id
        or not _candidate_matches(db, job)
    ):
        raise ValueError(_STALE_CANDIDATE)


def require_running(db: Session, attempt: JobAttempt) -> JobData:
    """领域写事务中复验作业代次，绑定外部请求前不得接受终态或取消。"""
    job = _require(db, attempt, frozenset({"running"}))
    if not _candidate_matches(db, job):
        raise ValueError(_STALE_CANDIDATE)
    return job


def get_job(job_id: str) -> JobData | None:
    """读取一个已经提交的作业快照。"""
    with get_session() as db:
        return _lookup(db, job_id)


def iter_active_jobs() -> Iterator[JobData]:
    """按 status 索引分页扫描活动记录，不受界面显示上限或历史完成记录数量影响。"""
    seen: set[str] = set()
    after = ""
    while True:
        with get_session() as db:
            rows = db.exec(
                select(WebJobRecord)
                .where(col(WebJobRecord.status).in_(_ACTIVE_TUPLE), WebJobRecord.job_id > after)
                .order_by(WebJobRecord.job_id)
                .limit(128)
            ).all()
        if not rows:
            break
        after = rows[-1].job_id
        for row in rows:
            job = decode_job(row.payload_json)
            seen.add(job["id"])
            if job["status"] in ACTIVE:
                yield job

    legacy_after = ""
    while True:
        with get_session() as db:
            legacy_rows = db.exec(
                select(AppSetting)
                .where(AppSetting.key_prefix(_PREFIX), AppSetting.key > legacy_after)
                .order_by(AppSetting.key)
                .limit(128)
            ).all()
        if not legacy_rows:
            return
        legacy_after = legacy_rows[-1].key
        for legacy in legacy_rows:
            job = decode_job(legacy.value)
            if job["id"] not in seen and job["status"] in ACTIVE:
                yield job


def list_jobs(limit: int = 100, *, owner: str | None = None) -> list[JobData]:
    """按当前权限范围返回最新持久状态，同时间戳保持插入顺序并拒绝损坏记录。"""
    with get_session() as db:
        is_sqlite = db.get_bind().dialect.name == "sqlite"
        position = literal_column("rowid", type_=Integer) if is_sqlite else literal_column("0", type_=Integer)

        def candidates() -> Iterator[tuple[JobData, int]]:
            seq_base = 0
            with db.exec(
                select(WebJobRecord.job_id, WebJobRecord.payload_json, position).execution_options(yield_per=64)
            ) as rows:
                for key, raw, row_pos in rows:
                    decoded = decode_job(raw)
                    if key != decoded["id"]:
                        raise ValueError("Web 作业记录编号不一致")
                    seq_base = max(seq_base, int(row_pos) + 1)
                    if owner is None or decoded["owner"] == owner:
                        yield decoded, int(row_pos)

            # 按主键查询是否已迁移，仍校验每一条历史记录，包括不可见和重复项。
            migrated = exists().where(WebJobRecord.job_id == func.substr(AppSetting.key, len(_PREFIX) + 1))
            legacy = select(AppSetting.key, AppSetting.value, position, migrated).where(AppSetting.key_prefix(_PREFIX))
            with db.exec(legacy.execution_options(yield_per=64)) as rows:
                for key, raw, row_pos, shadowed in rows:
                    decoded = decode_job(raw)
                    if key != _PREFIX + decoded["id"]:
                        raise ValueError("Web 作业历史记录编号不一致")
                    if not shadowed and (owner is None or decoded["owner"] == owner):
                        yield decoded, seq_base + int(row_pos)

        latest = nlargest(max(1, min(limit, 500)), candidates(), key=lambda pair: (pair[0]["updated_at"], -pair[1]))
        return [job for job, _ in latest]


def operation_key(job: JobData) -> str | None:
    """按原始主题区分新旧网感请求，保留其他作业的键语义。"""
    topic = job["payload"].get("topic")
    if job["type"] == "trend_collect" and isinstance(topic, str) and job["dedup_key"]:
        return f"trend-collect:topic:{topic}" if topic else "trend-collect:default"
    return job["dedup_key"]


def _active_match(db: Session, job: JobData) -> JobData | None:
    key = operation_key(job)
    if not key:
        return None
    keys = {key}
    if job["type"] == "trend_collect":
        keys.add(f"trend-collect:{job['payload'].get('topic') or 'default'}")
    matches = db.exec(
        select(WebJobRecord.payload_json).where(
            WebJobRecord.owner == job["owner"],
            WebJobRecord.job_type == job["type"],
            col(WebJobRecord.dedup_key).in_(keys),
            col(WebJobRecord.status).in_(_ACTIVE_TUPLE),
        )
    )
    try:
        for raw in matches:
            matched = decode_job(raw)
            if operation_key(matched) == key:
                return matched
    finally:
        matches.close()
    shadowed = exists().where(AppSetting.key == _PREFIX + WebJobRecord.job_id)
    legacy = db.exec(select(AppSetting).where(AppSetting.key_prefix(_PREFIX), ~shadowed)).yield_per(128)
    try:
        for row in legacy:
            existing = decode_job(row.value)
            if row.key != _PREFIX + existing["id"]:
                raise ValueError("Web 作业历史记录编号不一致")
            if (
                existing["status"] in ACTIVE
                and existing["owner"] == job["owner"]
                and existing["type"] == job["type"]
                and operation_key(existing) == key
            ):
                return existing
    finally:
        legacy.close()
    return None


def _bind_import_job(db: Session, job: JobData) -> None:
    if job["type"] != "local_import":
        return
    from app.db.import_records import get_import, save_import

    import_id = job["payload"]["import_id"]
    if not isinstance(import_id, str):
        raise JobConflict("导入编号无效")
    try:
        record = get_import(import_id, db)
    except LookupError as exc:
        raise JobConflict("录播导入已移除") from exc
    if record.owner != job["owner"]:
        raise JobConflict("录播导入与作业不匹配")
    if record.job_id == job["id"] or record.session_id is not None:
        return
    if record.job_id and (
        db.get(WebJobRecord, record.job_id) is not None or db.get(AppSetting, _PREFIX + record.job_id) is not None
    ):
        raise JobConflict("录播导入已有其他作业")
    record.job_id = job["id"]
    save_import(db, record)


@media_reference_scope()
def register(job: JobData) -> JobData:
    """在同一事务内通过复合去重索引登记并幂等去重。"""
    validate_job(job)
    if job["status"] != "queued" or job["attempt"] != 1 or job["result"] is not None:
        raise ValueError("新作业必须从首个排队代次登记")
    with get_session() as db:
        _lock(db)
        if job["type"] in CANDIDATE_JOBS:
            identity = _candidate_identity(db, job["payload"]["candidate_id"])
            if identity is None or job["payload"].get("candidate_identity", identity) != identity:
                raise JobConflict(_STALE_CANDIDATE)
            job["payload"] = {**job["payload"], "candidate_identity": identity}
        existing = _active_match(db, job)
        if existing is not None:
            payload = job["payload"]
            if job["type"] == "review_rerender":
                # 输出版本由服务端为每次点击随机生成，不属于用户选择的剪辑参数。
                payload = {**payload, "version": existing["payload"]["version"]}
            if existing["payload"] != payload:
                raise JobConflict("相同作业去重键对应不同请求，请等待原操作结束")
            _bind_import_job(db, existing)
            return existing

        check_flash_conflict(db, job)
        if db.get(WebJobRecord, job["id"]) is not None or db.get(AppSetting, f"{_PREFIX}{job['id']}") is not None:
            raise ValueError("作业标识已经登记")
        _write(db, job)
        _bind_import_job(db, job)
    return job


def claim(attempt: JobAttempt) -> JobData:
    """只有当前排队代次可以领取一次执行权。"""
    with get_session() as db:
        _lock(db)
        job = _require(db, attempt, frozenset({"queued"}))
        if not _candidate_matches(db, job):
            job.update(status="failed", message=_STALE_CANDIDATE, error=_STALE_CANDIDATE, finished_at=now_iso())
        else:
            job.update(status="running", progress=1, message="开始执行", started_at=now_iso())
        _write(db, job)
    if job["status"] == "failed":
        raise JobSuperseded(_STALE_CANDIDATE)
    return job


def report(attempt: JobAttempt, progress: int, message: str) -> None:
    """拒绝旧代次或终态之后的进度写入。"""
    with get_session() as db:
        _lock(db)
        job = _require(db, attempt, frozenset({"running"}))
        job.update(progress=max(job["progress"], min(99, max(0, progress))), message=sanitize_diagnostic(message))
        _write(db, job)


@contextmanager
def result_transaction(attempt: JobAttempt) -> Iterator[Session]:
    """领域写入业务结果的事务；必须在退出前共同写入成功终态。"""
    with get_session() as db:
        _lock(db)
        require_running(db, attempt)
        yield db
        _require(db, attempt, frozenset({"succeeded"}))


def complete(db: Session, attempt: JobAttempt, result: dict[str, JsonValue]) -> None:
    """在领域当前事务内验证提交条件并记录成功，不自行提交。"""
    job = _require(db, attempt, frozenset({"running"}))
    job.update(status="succeeded", progress=100, message="执行完成", result=result, finished_at=now_iso())
    _write(db, job)


def finish(attempt: JobAttempt, result: dict[str, JsonValue]) -> None:
    """完成没有本地业务写入的计算或外部结果核对。"""
    with result_transaction(attempt) as db:
        complete(db, attempt, result)


def fail(attempt: JobAttempt, error: str | None) -> None:
    """记录执行结束；取消意图优先，已提交终态和新代次不可覆盖。"""
    with get_session() as db:
        _lock(db)
        job = _read(db, attempt.job_id)
        if job["attempt"] != attempt.number or job["status"] in TERMINAL:
            return
        cancelled = job["status"] == "cancelling" or error is None
        job.update(
            status="cancelled" if cancelled else "failed",
            message="作业已取消" if cancelled else "执行失败，请查看错误详情后处理",
            error=None if cancelled else sanitize_diagnostic(error),
            finished_at=now_iso(),
        )
        _write(db, job)


def cancel(job_id: str, actor: str, *, is_admin: bool = False) -> JobData:
    """在结果提交共用的写事务内封锁后续提交。"""
    with get_session() as db:
        _lock(db)
        job = _read(db, job_id)
        _authorize(job, actor, is_admin)
        if job["status"] in TERMINAL:
            raise ValueError("作业已经结束")
        if job["status"] != "queued" and not job["cancellable_while_running"]:
            raise ValueError("该操作开始后不能安全取消，请等待结果")
        queued = job["status"] == "queued"
        job.update(
            status="cancelled" if queued else "cancelling",
            message="已取消等待中的作业" if queued else "正在停止当前操作",
            finished_at=now_iso() if queued else None,
        )
        _write(db, job)
    return job


@media_reference_scope()
def retry(job_id: str, actor: str, *, is_admin: bool = False) -> JobData:
    """开启新代次，保留作业标识和原权限主体。"""
    with get_session() as db:
        _lock(db)
        job = _read(db, job_id)
        _authorize(job, actor, is_admin)
        if job["status"] not in {"failed", "cancelled"}:
            raise ValueError("只有失败或已取消的作业可以重试")
        if job["type"] == "local_import":
            from app.db.import_records import get_import

            import_id = job["payload"]["import_id"]
            if not isinstance(import_id, str):
                raise ValueError("导入编号无效")
            try:
                record = get_import(import_id, db)
            except LookupError as exc:
                raise ValueError("导入记录不存在") from exc
            if record.owner != job["owner"] or record.job_id not in (None, job_id):
                raise ValueError("录播导入与作业不匹配")
            if record.session_id is None and (not record.sealed or not record.uploads_complete()):
                raise ValueError("请在录播导入页继续上传缺失的文件并重新启动")
        if _active_match(db, job) is not None:
            raise ValueError("已有使用相同去重键的活动作业，请等待原操作结束")
        if not _candidate_matches(db, job):
            raise ValueError(_STALE_CANDIDATE)
        check_flash_conflict(db, job)
        _archive_export_window(db, job)
        job.update(
            status="queued",
            progress=0,
            message="等待重试",
            result=None,
            error=None,
            attempt=job["attempt"] + 1,
            started_at=None,
            finished_at=None,
        )
        _write(db, job)
    return job


@media_reference_scope()
def recover(
    attempt: JobAttempt,
    *,
    resolve: Callable[[Session, JobData], dict[str, JsonValue] | None] | None = None,
) -> JobData:
    """启动时清算旧执行；安全操作以新代次恢复，外部效果保持待核对。"""
    with get_session() as db:
        _lock(db)
        job = _require(db, attempt, ACTIVE)
        if job["status"] == "cancelling":
            job.update(status="cancelled", message="服务重启后确认取消", finished_at=now_iso(), recovered=True)
        elif not _candidate_matches(db, job):
            job.update(
                status="failed", message=_STALE_CANDIDATE, error=_STALE_CANDIDATE, finished_at=now_iso(), recovered=True
            )
        elif job["status"] == "running" and not job["cancellable_while_running"]:
            result = resolve(db, job) if resolve is not None else None
            if result is not None:
                job.update(
                    status="succeeded",
                    progress=100,
                    message="已恢复已确认的业务结果",
                    result=result,
                    error=None,
                    finished_at=now_iso(),
                    recovered=True,
                )
            else:
                job.update(
                    status="failed",
                    message="服务中断，外部结果需要人工核对",
                    error="为防止重复上传，未自动重试；请先核对平台结果",
                    finished_at=now_iso(),
                    recovered=True,
                )
        elif job["status"] == "running":
            _archive_export_window(db, job)
            job.update(
                status="queued",
                progress=0,
                message="服务重启后重新排队",
                recovered=True,
                attempt=job["attempt"] + 1,
                started_at=None,
                finished_at=None,
            )
        _write(db, job)
    return job
