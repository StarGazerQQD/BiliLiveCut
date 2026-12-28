# ruff: noqa: D100
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import statistics
import tempfile
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

import numpy as np
import psutil

if TYPE_CHECKING:
    from collections.abc import Iterator

    from scripts.vector_candidates import CandidateIndex, Partition

_QUERIES = (
    "星河",
    "星河大赛",
    "围棋",
    "讲解",
    "主播回放",
    "复盘",
    "棋局",
    "比赛解说",
    "回看",
    "上期直播",
    "天体物理",
    "雨",
)


def _partition(rows: int, visible: int) -> Partition:
    from app.analysis.knowledge import Scope, Statement, create_entry
    from app.analysis.semantic_index import build_index
    from app.analysis.vector_search import _selected, verify
    from app.analysis.vector_store import directory, opened
    from app.db.search_epochs import ensure_epoch
    from app.db.session import get_session
    from scripts.benchmark_hybrid import _seed
    from scripts.vector_candidates import Partition

    _seed(rows, visible)
    with get_session() as db:
        for i in range(12):
            create_entry(
                db,
                Scope(kind="global", key="global"),
                Statement(topic=f"比赛解说{i}", body="复盘这次星河大赛的棋局。" * 93),
                [],
                actor="fixture",
            )
    item = build_index()
    token = ensure_epoch()
    with opened(directory(item.library), item) as reader, get_session() as db:
        # 基准新库仅有初始修订，不接受用户指定的语料或数据库。
        allowed = (
            db.connection()
            .exec_driver_sql("""
            SELECT key FROM app_settings WHERE key GLOB 'knowledge:v1:revision:*'
              AND json_extract(value,'$.scope.kind')='global'
              AND json_extract(value,'$.decision')!='withdrawn' ORDER BY key
        """)
            .scalars()
        )
        keys = []
        vectors = []
        scope = hashlib.sha256(json.dumps([token, item.generation, item.format_id, "global"]).encode())
        for key, slot in _selected(reader, allowed, False):
            scope.update(json.dumps([key, slot]).encode())
            keys.append(key)
            vectors.append(reader.row(slot))
    verify(token)
    if len(set(keys)) != rows * visible // 100 + 12:
        raise AssertionError("合成授权域与来源映射不一致")
    return Partition(scope.digest(), tuple(keys), tuple(vectors))


def _matrix(data: bytes) -> np.ndarray:
    return np.frombuffer(data, dtype="<f4").reshape(-1, 512)


@contextmanager
def _backend(name: str, part: Partition, path: Path, ef: int) -> Iterator[CandidateIndex]:
    from scripts.vector_candidates import CandidateIndex

    if name == "hnswlib":
        import hnswlib

        index = hnswlib.Index(space="ip", dim=512)
        index.init_index(max_elements=len(part.rows), ef_construction=200, M=16, random_seed=125)
        for start in range(0, len(part.rows), 2048):
            block = _matrix(b"".join(part.rows[start : start + 2048]))
            index.add_items(block, np.arange(start, start + len(block)), num_threads=1)
        index.save_index(str(path))
        del index
        loaded = hnswlib.Index(space="ip", dim=512)
        loaded.load_index(str(path))
        loaded.set_ef(ef)

        def ann(needle: bytes, k: int) -> list[int]:
            labels, _ = loaded.knn_query(_matrix(needle), k=k, num_threads=1)
            return labels[0].tolist()

        yield CandidateIndex(part.identity, ann)
        return

    import sqlite_vec

    with closing(sqlite3.connect(path)) as db:
        db.enable_load_extension(True)
        try:
            sqlite_vec.load(db)
        finally:
            db.enable_load_extension(False)
        db.execute("CREATE VIRTUAL TABLE vectors USING vec0(embedding float[512] distance_metric=cosine)")
        with db:
            db.executemany("INSERT INTO vectors(rowid,embedding) VALUES(?,?)", enumerate(part.rows))

        def knn(needle: bytes, k: int) -> list[int]:
            return [
                r[0]
                for r in db.execute(
                    "SELECT rowid FROM vectors WHERE embedding MATCH ? AND k=? ORDER BY distance", (needle, k)
                )
            ]

        yield CandidateIndex(part.identity, knn)


def _measure_exact(part: Partition, data: bytes, exact: list[float]) -> list[str]:
    start = perf_counter()
    keys = part.rank(data)
    exact.append(perf_counter() - start)
    return keys


def _times(samples: list[float]) -> list[float]:
    return [
        round(statistics.median(samples) * 1000, 3),
        round(sorted(samples)[(len(samples) * 95 - 1) // 100] * 1000, 3),
    ]


def run(folder: Path, args: argparse.Namespace) -> None:
    """比较候选加精排和同输入精确检索，不计查询编码和应用层回表时间。"""
    from loguru import logger

    from app.accelerators.dispatcher import get_native_abi_info
    from app.analysis.hybrid import fuse, query_vector
    from app.core.paths import storage_root
    from app.db.session import engine, init_db
    from scripts.vector_candidates import recall

    if Path(engine.url.database or "").resolve() != folder / "bench.db" or storage_root() != folder / "storage":
        raise ValueError("评测必须使用全新隔离目录")
    logger.disable("app")
    init_db()
    try:
        part = _partition(args.rows, args.visible)
        from sqlalchemy import text

        from app.analysis.knowledge_search import lexical_statement
        from app.db.session import get_session, search_connection

        with get_session() as db:
            literals = []
            for q in _QUERIES:
                params: dict[str, object] = {}
                sql = lexical_statement(q, " WHERE json_extract(s.value,'$.scope.kind')='global'", params)
                literals.append(list(search_connection(db).execute(text(sql), params).scalars()))
        queries = [query_vector(q) for q in _QUERIES]
        visible = set(part.sources)
        if any(not set(keys) <= visible for keys in literals):
            raise AssertionError("词法候选不属于评测域")
        process = psutil.Process()
        for name in args.backend:
            path = folder / f"{name}.index"
            started = perf_counter()
            with _backend(name, part, path, args.ef) as index:
                build = perf_counter() - started
                exact = []
                candidate = []
                recalls = []
                direct = []
                by_mode: dict[str, list[float]] = defaultdict(list)
                order_changes = page_changes = 0
                routes: Counter[str] = Counter()
                empty = 0

                for i in range(args.repeats):
                    for n, needle in enumerate(queries):
                        before = (n + i) % 2 == 0
                        truth = _measure_exact(part, needle, exact) if before else None
                        start = perf_counter()
                        mode, result = index.route(part, needle, stable=True)
                        candidate.append(perf_counter() - start)
                        by_mode[mode].append(candidate[-1])
                        routes[mode] += 1
                        if truth is None:
                            truth = _measure_exact(part, needle, exact)
                        if not set(result) <= visible:
                            raise AssertionError("出现域外来源")
                        order_changes += int(result != truth)
                        page_changes += int(fuse(literals[n], truth)[:50] != fuse(literals[n], result)[:50])
                        value = recall(truth, result)
                        if value is None:
                            empty += 1
                            if result:
                                raise AssertionError("空基准产生额外来源")
                        else:
                            recalls.append(value)
                            if mode == "candidate":
                                direct.append(value)
                print(
                    json.dumps(
                        dict(
                            rows=args.rows,
                            visible=args.visible,
                            blocks=len(part.rows),
                            method=name,
                            version=version(name),
                            native=get_native_abi_info()["backend"],
                            sqlite=sqlite3.sqlite_version,
                            build_s=round(build, 4),
                            index_bytes=path.stat().st_size,
                            rss=process.memory_info().rss,
                            ef=args.ef if name == "hnswlib" else None,
                            queries=len(queries),
                            empty=empty,
                            routes=routes,
                            exact_ms=_times(exact),
                            candidate_ms=_times(candidate),
                            by_mode_ms={key: _times(values) for key, values in by_mode.items()},
                            direct_worst=min(direct, default=None),
                            order_changes=order_changes,
                            first_page_changes=page_changes,
                            mean=round(statistics.mean(recalls), 5) if recalls else None,
                            worst=min(recalls, default=None),
                        )
                    ),
                    flush=True,
                )
    finally:
        engine.dispose()


def main() -> None:
    """仅接受样本数量和后端参数，SQLite 扩展只在评测创建的隔离库中加载。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=10000)
    parser.add_argument("--visible", type=int, choices=[1, 10, 100], default=100)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--ef", type=int, default=512)
    parser.add_argument("--backend", choices=["hnswlib", "sqlite-vec"], nargs="+", default=["hnswlib", "sqlite-vec"])
    args = parser.parse_args()
    if (
        not 1 <= args.rows <= 1_000_000
        or not 1 <= args.repeats <= 100
        or args.ef < 400
        or len(set(args.backend)) != len(args.backend)
    ):
        parser.error("样本量、重复数、搜索宽度或后端列表无效")
    with tempfile.TemporaryDirectory(prefix="blc-routes-") as folder:
        root = Path(folder).resolve()
        os.environ.update(
            DATABASE_URL=f"sqlite:///{root.as_posix()}/bench.db",
            STORAGE_ROOT=str(root / "storage"),
            BLC_APP_ROOT=str(root),
            ASR_NO_MODEL_DOWNLOAD="1",
        )
        run(root, args)


if __name__ == "__main__":
    main()
