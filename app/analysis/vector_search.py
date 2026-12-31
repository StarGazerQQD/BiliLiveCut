# ruff: noqa: D100
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from itertools import islice
from typing import TYPE_CHECKING

from app.accelerators.dispatcher import embedding_topk
from app.analysis import hybrid
from app.analysis.search_pages import Window, identity, pages
from app.analysis.vector_store import Reader, directory, opened, ready
from app.core.cancellation import check_cancellation
from app.core.config import settings
from app.db.search_epochs import Epoch, epoch
from app.db.session import get_session
from app.models.optional_assets import bge_directory, verify_bge

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from sqlmodel import Session

    from app.analysis.vector_store import Manifest


@contextmanager
def watch_scan(active: bool) -> Iterator[Callable[[], None]]:
    """未安装触发器的逐次扫描需在同一独立连接比较两次提交版本。"""
    if not active or settings.hybrid_index_enabled:
        yield check_cancellation
        return
    with get_session() as observer:
        conn = observer.connection()
        tracked = epoch(observer)
        initial = conn.exec_driver_sql("PRAGMA data_version").scalar_one()

        def verify_scan() -> None:
            if tracked:
                if epoch(observer) != tracked:
                    raise hybrid.SearchUnavailable("扫描期间来源发生变化，请重新查询")
            elif conn.exec_driver_sql("PRAGMA data_version").scalar_one() != initial:
                raise hybrid.SearchUnavailable("扫描期间媒体库已更新，请重新查询")

        yield verify_scan


def snapshot(db: Session) -> Epoch | None:
    """在解析权限和词面之前固定提交水位。旧路径不依赖索引文件。"""
    conn = db.connection()
    if not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN")
    if not settings.hybrid_index_enabled:
        return None
    if not hybrid.installed():
        raise hybrid.SearchUnavailable("请先安装本地中文检索模型和依赖，或取消混合检索")
    with hybrid.search_guard(exclusive=False):
        verify_bge(bge_directory())
        token = epoch(db)
        with _check_generation(token):
            ready(token)
    return token


def verify(token: Epoch | None) -> None:
    """从独立连接复核，外层读事务可能仍持有旧快照。"""
    if token is not None:
        with get_session() as db:
            if epoch(db) != token:
                raise hybrid.SearchUnavailable("检索期间来源已更新，请稍后重试")


@contextmanager
def _check_generation(token: Epoch | None) -> Iterator[None]:
    try:
        yield
    except (OSError, sqlite3.DatabaseError, ValueError):
        # 旧代被清理时优先报告来源更新，水位未变才按原始错误处理。
        verify(token)
        raise


def _selected(reader: Reader, allowed: Iterable[str], history: bool) -> Iterator[tuple[str, int]]:
    keys = iter(allowed)
    while batch := list(islice(keys, 2048)):
        check_cancellation()
        for source, slot in reader.db.execute(
            "SELECT p.source,p.slot FROM json_each(?) h CROSS JOIN parts p ON p.source=h.value",
            (json.dumps(batch),),
        ):
            yield (source.rsplit(":", 2)[0] if history else source), slot


def indexed(
    token: Epoch,
    query: str,
    allowed: Callable[[], Iterable[str]],
    lexical: Callable[[], list[str]],
    *,
    filters: str,
    lexical_version: str | None,
    args: dict[str, object],
    offset: int,
    limit: int,
    history: bool = False,
) -> Window:
    """在有效修订中复用完整排名，只有首次请求需要展开全部来源。"""
    with hybrid.search_guard(exclusive=False):
        with _check_generation(token):
            item = ready(token)
        scope = ("history:" if history else "knowledge:") + filters
        semantic_key = identity(token, item.generation, item.format_id, query, scope, args)
        key_hash = identity(
            token, item.generation, item.format_id, query, scope, args | {"fts_revision": lexical_version}
        )
        hit = pages.get(key_hash, offset, limit)
        if hit is not None:
            return hit
        reusable = pages.get(semantic_key, 0, 100)
    with hybrid.search_guard():
        if reusable is None:
            semantic = _semantic(token, item, query, allowed, history)
        else:
            semantic = reusable.hits
        keys = hybrid.fuse(lexical(), semantic)
    verify(token)
    if reusable is None:
        pages.remember(semantic_key, semantic)
    pages.remember(key_hash, keys)
    return Window(keys[offset : offset + limit], len(keys))


def _semantic(
    token: Epoch, item: Manifest, query: str, allowed: Callable[[], Iterable[str]], history: bool
) -> list[str]:
    with _check_generation(token), opened(directory(token.library), item) as reader:
        vector = hybrid.query_vector(query)
        sources = exact_sources(vector, _selected(reader, allowed(), history), reader)
        verify(token)
        return sources


def exact_sources(vector: bytes, rows: Iterator[tuple[str, int]], read: Reader | Callable[[int], bytes]) -> list[str]:
    """精排授权片段并按原始来源取最大分，评测与正式查询共享同一规则。"""
    top: dict[str, float] = {}
    while batch := list(islice(rows, 2048)):
        check_cancellation()
        if isinstance(read, Reader):
            hits = read.scores(vector, [slot for _, slot in batch], 0.50)
        else:
            hits = embedding_topk(vector, [read(slot) for _, slot in batch], len(batch), 0.50)
        for idx, score in hits:
            key = batch[idx][0]
            top[key] = max(score, top.get(key, 0.0))
        top = dict(sorted(top.items(), key=lambda pair: (-pair[1], pair[0]))[:100])
    return list(top)
