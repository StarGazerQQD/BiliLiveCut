# ruff: noqa: D100
from __future__ import annotations

import json
from contextlib import contextmanager
from itertools import islice
from typing import TYPE_CHECKING

from app.accelerators.dispatcher import embedding_topk
from app.analysis import hybrid
from app.analysis.vector_store import directory, opened, ready
from app.core.cancellation import check_cancellation
from app.core.config import settings
from app.db.search_epochs import Epoch, epoch
from app.db.session import get_session
from app.models.optional_assets import bge_directory, verify_bge

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from sqlmodel import Session

    from app.analysis.vector_store import Reader


@contextmanager
def watch_scan(active: bool) -> Iterator[Callable[[], None]]:
    """未安装触发器的逐次扫描需在同一独立连接比较两次提交版本。"""
    if not active or settings.hybrid_index_enabled:
        yield check_cancellation
        return
    with get_session() as observer:
        conn = observer.connection()
        initial = conn.exec_driver_sql("PRAGMA data_version").scalar_one()

        def verify_scan() -> None:
            if conn.exec_driver_sql("PRAGMA data_version").scalar_one() != initial:
                raise hybrid.SearchUnavailable("扫描期间媒体库已更新，请重新查询")

        yield verify_scan


def snapshot(db: Session) -> Epoch | None:
    """在解析权限和词面之前固定提交水位。旧路径不依赖索引文件。"""
    if not settings.hybrid_index_enabled:
        return None
    if not hybrid.installed():
        raise hybrid.SearchUnavailable("请先安装本地中文检索模型和依赖，或取消混合检索")
    with hybrid.search_guard():
        verify_bge(bge_directory())
        token = epoch(db)
        ready(token)
    return token


def verify(token: Epoch | None) -> None:
    """从独立连接复核，外层读事务可能仍持有旧快照。"""
    if token is not None:
        with get_session() as db:
            if epoch(db) != token:
                raise hybrid.SearchUnavailable("检索期间来源已更新，请稍后重试")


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
    token: Epoch, query: str, allowed: Iterable[str], lexical: list[str], *, history: bool = False
) -> list[str]:
    """仅计算主库已授权的行，每个来源取所有片段中的最高分。"""
    with hybrid.search_guard(), opened(directory(token.library), ready(token)) as reader:
        vector = hybrid.query_vector(query)
        top: dict[str, float] = {}
        rows = _selected(reader, allowed, history)
        while batch := list(islice(rows, 2048)):
            check_cancellation()
            flat = b"".join(reader.row(slot) for _, slot in batch)
            for idx, score in embedding_topk(vector, flat, len(batch)):
                if score < 0.50:
                    break
                key = batch[idx][0]
                top[key] = max(score, top.get(key, 0.0))
            top = dict(sorted(top.items(), key=lambda pair: (-pair[1], pair[0]))[:100])
        return hybrid.fuse(lexical, list(top))
