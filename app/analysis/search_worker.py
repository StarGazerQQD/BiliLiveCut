# ruff: noqa: D100
from __future__ import annotations

import asyncio
import sqlite3

from filelock import Timeout
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError

from app.analysis import hybrid
from app.analysis.semantic_index import SourceChanged, build_index
from app.core.cancellation import OperationCancelledError, cancellation_scope
from app.core.execution import run_sync
from app.core.resource_budget import acquire_resources, release_resources
from app.core.runtime_settings import process_settings
from app.db.search_epochs import listen_for_sources
from app.pipeline.storage_lifecycle import recording_pressure


class SearchWorker:
    """可选本地检索服务，后台只有一个构建者，停止时等待线程释放文件。"""

    def __init__(self) -> None:
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._failure: str | None = None

    def _refresh(self) -> None:
        if not process_settings().hybrid_index_enabled or not hybrid.installed():
            return
        pressure = recording_pressure()
        if pressure.disk_state != "ok" or not acquire_resources(cpu=1, memory_mb=256, recording=pressure.recording):
            return
        try:
            from onnxruntime.capi.onnxruntime_pybind11_state import Fail, InvalidArgument, RuntimeException

            with cancellation_scope(
                lambda: self._stop.is_set() or not process_settings().hybrid_index_enabled, poll_interval_s=1
            ):
                try:
                    build_index()
                except (Fail, InvalidArgument, RuntimeException) as exc:
                    raise hybrid.SearchUnavailable("后台检索模型不可用") from exc
        finally:
            release_resources(cpu=1, memory_mb=256)

    async def _run(self) -> None:
        with listen_for_sources(self._wake):
            await self._maintain()

    async def _maintain(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                await run_sync(self._refresh)
            except SourceChanged:
                self._failure = None
                continue
            except (OperationCancelledError, Timeout):
                if self._stop.is_set():
                    break
            except (OSError, ImportError, ValueError, RuntimeError, sqlite3.Error, SQLAlchemyError) as exc:
                name = type(exc).__name__
                if name != self._failure:
                    logger.warning("后台混合索引暂不可用，将重新检查，类型 {}", name)
                    self._failure = name
            else:
                self._failure = None
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=15)
            except TimeoutError:
                continue

    async def start(self) -> None:
        """模型不存在时不加载权重、不安装主库触发器。"""
        if self._task is None:
            self._stop = asyncio.Event()
            self._wake = asyncio.Event()
            self._task = asyncio.create_task(self._run(), name="hybrid-index")

    def request_stop(self) -> None:
        """广播协作式取消。"""
        self._stop.set()
        self._wake.set()

    async def stop(self) -> None:
        """等待构建停止，不遗留未收尾的写入。"""
        self.request_stop()
        if self._task:
            await self._task
            self._task = None
