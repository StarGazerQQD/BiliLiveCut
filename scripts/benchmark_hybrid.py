# ruff: noqa: D100
from __future__ import annotations

import argparse
import cProfile
import json
import os
import platform
import sqlite3
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, Event, Thread

import psutil


def _seed(rows: int, visible: int) -> None:
    """生成固定的唯一分块，百分之十命中短语，其余仅含共同短词。"""
    from app.analysis.knowledge import REVISION, Scope, Statement, Version, scope_for
    from app.db.session import get_session

    with get_session() as db:
        other = scope_for(db, "user", None, "different-user", initialize=True)
        public = Scope(kind="global", key="global")
        for start in range(0, rows, 2048):
            batch = []
            for i in range(start, min(start + 2048, rows)):
                entry = f"{i + 125:032x}"
                topic = "星河大赛" if i % 10 == 0 else "围棋讲解"
                version = Version(
                    entry=entry,
                    sequence=1,
                    scope=public if i < rows * visible // 100 else other,
                    statement=Statement(topic=topic, body=f"主播回放 {i:08d}"),
                    evidence=[],
                    origin="manual",
                    decision="pending",
                    action="create",
                    actor="fixture",
                    recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
                batch.append((f"{REVISION}{entry}:0000000000000001", version.model_dump_json()))
            db.connection().exec_driver_sql(
                "INSERT INTO app_settings(key,value,updated_at) VALUES (?,?,'2026-01-01 00:00:00')", batch
            )


def _profile(profile: cProfile.Profile) -> dict[str, tuple[int, float]]:
    result = {}
    names = {"_encode", "_vectors", "_chunks", "_semantic", "embedding_topk", "fuse", "search", "indexed", "_selected"}
    for row in profile.getstats():
        code = row.code
        if (
            not isinstance(code, str)
            and code.co_name in names
            and Path(code.co_filename).stem
            in {"knowledge_search", "hybrid", "dispatcher", "speedups_round2", "vector_search"}
        ):
            result[f"{Path(code.co_filename).stem}.{code.co_name}"] = (row.callcount, round(row.totaltime, 4))
    return result


def run(root: Path, args: argparse.Namespace) -> None:
    """仅在新建目录内使用项目原有的数据库、路由和推理入口。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from loguru import logger

    from app.accelerators import dispatcher
    from app.analysis.knowledge_search import search
    from app.core.paths import storage_root
    from app.db.session import engine, get_session, init_db
    from app.models.optional_assets import BGE_FILES, BGE_REVISION, bge_directory, verify_bge
    from app.web.routers.knowledge import router

    if Path(engine.url.database or "").resolve() != root / "bench.db" or storage_root() != root / "storage":
        raise RuntimeError("基准库或缓存路径没有隔离")
    verify_bge(bge_directory())
    logger.disable("app")
    init_db()
    process = psutil.Process()
    peak = {"rss": 0, "disk": 0}
    stop = Event()

    def sample() -> None:
        while not stop.is_set():
            peak["rss"] = max(peak["rss"], process.memory_info().rss)
            size = 0
            for file in root.rglob("*"):
                try:
                    if file.is_file():
                        size += file.stat().st_size
                except FileNotFoundError:
                    continue  # SQLite 会在提交后立即移除日志。
            peak["disk"] = max(peak["disk"], size)
            stop.wait(0.25)

    monitor = Thread(target=sample, daemon=True)
    monitor.start()
    try:
        with engine.connect() as conn:
            config = {
                p: conn.exec_driver_sql(f"PRAGMA {p}").scalar_one()
                for p in ("page_size", "journal_mode", "synchronous", "busy_timeout")
            }
        print(
            json.dumps(
                dict(
                    rows=args.rows,
                    visible=args.visible,
                    os=platform.platform(),
                    cpu=platform.processor(),
                    cores=os.cpu_count(),
                    sqlite=sqlite3.sqlite_version,
                    pragma=config,
                    backend=dispatcher.get_native_abi_info()["backend"],
                    model=BGE_REVISION,
                    hashes=BGE_FILES,
                )
            ),
            flush=True,
        )
        _seed(args.rows, args.visible)
        if not args.legacy:
            from app.analysis.semantic_index import build_index
            from app.analysis.vector_store import directory

            start = time.perf_counter()
            item = build_index()
            if build_index() != item:
                raise AssertionError("无修改却重新生成了索引")
            size = sum(f.stat().st_size for f in directory(item.library).iterdir())
            print(
                json.dumps(
                    dict(
                        build_s=round(time.perf_counter() - start, 4),
                        vectors=item.count,
                        encoded=item.encoded,
                        index_bytes=size,
                        **peak,
                    )
                ),
                flush=True,
            )
        app = FastAPI()
        app.include_router(router, prefix="/api")
        cache = root / "storage/search-cache/bge-v1.sqlite3"
        profile = cProfile.Profile()
        with TestClient(app) as client:

            def page(offset: int) -> tuple[int, int, float]:
                barrier.wait(timeout=30)
                start = time.perf_counter()
                res = client.get(
                    "/api/knowledge", params={"q": args.query, "hybrid": True, "offset": offset, "limit": 50}
                )
                duration = time.perf_counter() - start
                if res.status_code != 503:
                    res.raise_for_status()
                data = res.json()
                if any(x["scope"]["kind"] != "global" for x in data.get("items", [])):
                    raise AssertionError("返回了不可见来源")
                return res.status_code, data.get("total", -1), duration

            last_row = 0
            for offset in (0, 50, 5000):
                if offset == 5000 and not args.deep:
                    continue
                barrier = Barrier(args.workers)
                started = time.perf_counter()
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    responses = list(pool.map(page, [offset] * (args.repeats * args.workers)))
                successful = [s for status, _, s in responses if status == 200]
                elapsed = time.perf_counter() - started
                if not successful:
                    raise RuntimeError("所有查询均未完成")
                stats = dict(
                    offset=offset,
                    n=len(successful),
                    busy=len(responses) - len(successful),
                    totals=sorted({n for status, n, _ in responses if status == 200}),
                    p50=round(statistics.median(successful), 4),
                    p95=round(sorted(successful)[(len(successful) * 95 - 1) // 100], 4),
                    qps=round(len(successful) / elapsed, 4),
                    **peak,
                )
                if cache.exists():
                    with closing(sqlite3.connect(cache.as_uri() + "?mode=ro", uri=True)) as reader:
                        high = reader.execute("SELECT coalesce(max(rowid),0) FROM vectors").fetchone()[0]
                        stats.update(
                            cache_bytes=cache.stat().st_size,
                            inserted=high - last_row,
                            cached=reader.execute("SELECT count(*) FROM vectors").fetchone()[0],
                            free_pages=reader.execute("PRAGMA freelist_count").fetchone()[0],
                        )
                        last_row = high
                print(json.dumps(stats), flush=True)
        if args.profile:
            with get_session() as db, profile:
                search(db, "local-admin", query=args.query, hybrid=True, offset=50)
            print(json.dumps(_profile(profile)), flush=True)
    finally:
        stop.set()
        monitor.join()
        engine.dispose()


def main() -> None:
    """通过 python -m scripts.benchmark_hybrid 启动，不接受外部数据库路径。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--workers", type=int, choices=(1, 2, 4), default=1)
    parser.add_argument("--visible", type=int, choices=(1, 10, 100), default=100)
    parser.add_argument("--query", default="星河大赛")
    parser.add_argument("--deep", action="store_true")
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--legacy", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.rows <= 1_000_000 or args.repeats < 1:
        parser.error("请使用 1 到 1000000 条样本和正数轮次")
    with tempfile.TemporaryDirectory(prefix="blc-hybrid-") as folder:
        root = Path(folder).resolve()
        os.environ.update(
            DATABASE_URL=f"sqlite:///{root.as_posix()}/bench.db",
            STORAGE_ROOT=str(root / "storage"),
            BLC_APP_ROOT=str(root),
            HYBRID_INDEX_ENABLED="false" if args.legacy else "true",
            ASR_NO_MODEL_DOWNLOAD="1",
        )
        run(root, args)


if __name__ == "__main__":
    main()
