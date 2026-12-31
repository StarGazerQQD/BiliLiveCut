# ruff: noqa: D100
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING
from uuid import uuid4

from loguru import logger
from sqlmodel import select

from app.db.entities import AppSetting
from app.db.session import get_session
from app.models.authorization_revision import authorization_revisions

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from sqlmodel import Session

    from app.analysis.llm_providers import LLMProvider

_PREFIX = "model_balance_pause:v1:"
_queued_analysis = ContextVar("queued_analysis", default=False)
MESSAGE = "模型连接余额不足或需要付费，已暂停。请充值后在模型设置中恢复任务。"


class BalancePaused(RuntimeError):
    """当前任务没有可继续执行的付费路由，保留队列进度。"""


@contextmanager
def queued_analysis() -> Iterator[None]:
    """仅自动分析任务需要中断提交，交互请求仍返回结构化失败结果。"""
    token = _queued_analysis.set(True)
    try:
        yield
    finally:
        _queued_analysis.reset(token)


def defer_analysis(capability: str) -> None:
    """在自动分析耗尽全部路由时阻止提交降级结果。"""
    if capability == "analysis" and _queued_analysis.get():
        raise BalancePaused(MESSAGE)


def _key(connection_id: str, revision: int) -> str:
    return f"{_PREFIX}{revision}:{connection_id}"


def _identity(provider: LLMProvider) -> str:
    return provider.connection_id or f"legacy-{provider.id}"


def current_pauses(db: Session) -> dict[str, str]:
    """只公开当前授权版本的暂停编号，过期任务不能影响新凭据。"""
    revisions = authorization_revisions(db)
    result: dict[str, str] = {}
    for row in db.exec(select(AppSetting).where(AppSetting.key_prefix(_PREFIX))):
        _, _, identity = row.key.removeprefix(_PREFIX).partition(":")
        if row.key == _key(identity, revisions.get(identity, 0)):
            result[identity] = row.value
    return result


def pause(provider: LLMProvider) -> None:
    """仅持久化实际 402 拒绝，恢复操作必须匹配这一轮拒绝。"""
    identity = _identity(provider)
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if authorization_revisions(db).get(identity, 0) != provider.authorization_revision:
            return
        key = _key(identity, provider.authorization_revision)
        if db.get(AppSetting, key) is None:
            db.add(AppSetting(key=key, value=uuid4().hex))
            logger.warning("模型连接收到 HTTP 402，暂停自动任务 connection={}", identity)


def resume(connection_id: str, pause_id: str) -> bool:
    """原子解除指定暂停，不发送探测请求或重置已消费的请求预算。"""
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        revision = authorization_revisions(db).get(connection_id, 0)
        row = db.get(AppSetting, _key(connection_id, revision))
        if row is None or row.value != pause_id:
            return False
        db.delete(row)
        return True


def paused(provider: LLMProvider) -> bool:
    """在请求前独立复核最新暂停记录，不使用任务的配置缓存。"""
    with get_session() as db:
        return db.get(AppSetting, _key(_identity(provider), provider.authorization_revision)) is not None


def all_blocked(providers: Sequence[LLMProvider]) -> bool:
    """按领取任务的规则复核同一连接上不同模型共享的暂停记录。"""
    with get_session() as db:
        return blocked(db, providers)


def blocked(db: Session, providers: Sequence[LLMProvider]) -> bool:
    """无配置仍沿用原策略。强制搜索的路由不能静默退回无搜索请求。"""
    search_only = False
    for provider in providers:
        if search_only and not provider.deepseek_search_enabled:
            continue
        if db.get(AppSetting, _key(_identity(provider), provider.authorization_revision)) is None:
            return False
        if provider.deepseek_search_enabled:
            search_only = True
    return bool(providers)
