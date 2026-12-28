# ruff: noqa: D100
from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from functools import lru_cache
from importlib.util import find_spec
from threading import Lock
from typing import TYPE_CHECKING

import numpy as np

from app.accelerators.dispatcher import embedding_topk
from app.analysis.transcription.onnx_runtime import create_governed_onnx_session, governed_onnx_threads
from app.core.cancellation import OperationCancelledError, check_cancellation
from app.core.paths import storage_root
from app.models.optional_assets import BGE_FILES, BGE_REVISION, bge_directory, stamp, verify_bge

if TYPE_CHECKING:
    from pathlib import Path

    import onnxruntime as ort
    from tokenizers import Tokenizer

    from app.models.optional_assets import Stamp

_LOCK = Lock()
_INFERENCE = Lock()
_TOP = 100
_SIZE = 512 * 4


class SearchUnavailable(RuntimeError):
    """用户主动选择的本地混合检索暂时不可用。"""


@lru_cache(maxsize=1)
def _engine(root: Path, identity: tuple[Stamp, ...], threads: int) -> tuple[Tokenizer, ort.InferenceSession]:
    from tokenizers import Tokenizer

    verify_bge(root)
    tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=512)
    tokenizer.enable_padding()
    model, _ = create_governed_onnx_session(
        root / "model_quantized.onnx", preferred_device="cpu", explicit_threads=threads
    )
    if tuple(stamp(root / name) for name in BGE_FILES) != identity:
        raise ValueError("加载时检索模型发生变化")
    return tokenizer, model


def local_engine() -> tuple[Tokenizer, ort.InferenceSession]:
    """后台与前台共用同一版本的已校验模型。"""
    root = bge_directory()
    with _INFERENCE:
        return _engine(root, tuple(stamp(root / name) for name in BGE_FILES), governed_onnx_threads(max_threads=2))


def encode(engine: tuple[Tokenizer, ort.InferenceSession], texts: list[str]) -> list[bytes]:
    """串行化单批推理，不在建库期间持续持有查询锁。"""
    with _INFERENCE:
        result = _encode(engine, texts)
    check_cancellation()
    return result


def _encode(engine: tuple[Tokenizer, ort.InferenceSession], texts: list[str]) -> list[bytes]:
    check_cancellation()
    tokenizer, model = engine
    batch = tokenizer.encode_batch(texts)
    inputs = {
        name: np.asarray([getattr(t, field) for t in batch], dtype=np.int64)
        for name, field in (("input_ids", "ids"), ("token_type_ids", "type_ids"), ("attention_mask", "attention_mask"))
    }
    cls = model.run(["last_hidden_state"], inputs)[0][:, 0, :]
    norms = np.linalg.norm(cls, axis=1, keepdims=True)
    if cls.shape != (len(texts), 512) or not np.isfinite(norms).all() or np.any(norms <= 1e-8):
        raise ValueError("检索向量无效")
    return [v.tobytes() for v in (cls / norms).astype("<f4")]


def _cache_path() -> Path:
    folder = storage_root() / "search-cache"
    if folder.resolve() != folder:
        raise ValueError("检索缓存目录不能是链接")
    folder.mkdir(exist_ok=True)
    path = folder / "bge-v1.sqlite3"
    for suffix in ("", "-wal", "-shm", "-journal"):
        entry = folder / (path.name + suffix)
        if entry.resolve() != entry or (entry.exists() and (not entry.is_file() or entry.stat().st_nlink != 1)):
            raise ValueError("检索缓存文件无效")
    return path


def _chunks(documents: Iterable[tuple[str, str]]) -> Iterator[tuple[str, str]]:
    for key, body in documents:
        body = body.strip()
        for i in range(0, len(body), 416):
            yield key, body[i : i + 448]
            if i + 448 >= len(body):
                break


def _vectors(cache: sqlite3.Connection, engine: tuple[Tokenizer, ort.InferenceSession], texts: list[str]) -> bytes:
    keys = [hashlib.sha256((BGE_REVISION + "\0" + s).encode()).digest() for s in texts]
    values = {
        k: v
        for k, v in cache.execute(
            "SELECT digest,vec FROM vectors WHERE digest IN (" + ",".join("?" for _ in keys) + ")", keys
        )
        if isinstance(v, bytes) and len(v) == _SIZE
    }
    missing = {k: t for k, t in zip(keys, texts, strict=True) if k not in values}
    pending = list(missing)
    for i in range(0, len(pending), 8):
        subset = pending[i : i + 8]
        vectors = encode(engine, [missing[k] for k in subset])
        pairs = list(zip(subset, vectors, strict=True))
        with cache:
            cache.executemany("INSERT OR REPLACE INTO vectors(digest,vec) VALUES (?,?)", pairs)
        values.update(pairs)
    return b"".join(values[k] for k in keys)


def query_vector(query: str) -> bytes:
    """本地查询前缀固定，文档侧不添加。"""
    return encode(local_engine(), ["为这个句子生成表示以用于检索相关文章：" + query])[0]


def _semantic(query: str, documents: Iterable[tuple[str, str]]) -> list[str]:
    engine = local_engine()
    needle = query_vector(query)
    top: dict[str, float] = {}
    iterator = _chunks(documents)
    with closing(sqlite3.connect(_cache_path(), timeout=5)) as cache:
        from itertools import islice

        cache.execute("PRAGMA trusted_schema=OFF")
        cache.execute(
            "CREATE TABLE IF NOT EXISTS vectors(digest BLOB UNIQUE NOT NULL,vec BLOB NOT NULL CHECK(length(vec)=2048))"
        )
        # 每批先按原文身份去重，避免一个长文的多个片段挤掉其他结果。
        while batch := list(islice(iterator, 256)):
            check_cancellation()
            vectors = _vectors(cache, engine, [s for _, s in batch])
            for i, score in embedding_topk(needle, vectors, len(batch)):
                if score < 0.50:
                    break
                key = batch[i][0]
                top[key] = max(score, top.get(key, 0.0))
            top = dict(sorted(top.items(), key=lambda t: (-t[1], t[0]))[:_TOP])
        with cache:
            cache.execute(
                "DELETE FROM vectors WHERE rowid <= "
                "(SELECT rowid FROM vectors ORDER BY rowid DESC LIMIT 1 OFFSET 100000)"
            )
    return list(top)


def fuse(lexical: list[str], semantic: list[str]) -> list[str]:
    """按两路独立排名融合，同分时优先保留字面检索原有顺序。"""
    scores: dict[str, float] = {}
    for group in (lexical, semantic):
        for rank, key in enumerate(dict.fromkeys(group), 1):
            scores[key] = scores.get(key, 0.0) + 1 / (60 + rank)
    return sorted(scores, key=lambda key: -scores[key])


def installed() -> bool:
    """不联网探测本地依赖。"""
    return bge_directory().is_dir() and all(find_spec(p) is not None for p in ("tokenizers", "onnxruntime"))


@contextmanager
def _runtime_errors() -> Iterator[None]:
    from onnxruntime.capi.onnxruntime_pybind11_state import Fail, InvalidArgument, RuntimeException

    try:
        yield
    except (Fail, InvalidArgument, RuntimeException) as exc:
        raise SearchUnavailable("本地检索推理失败，请检查模型和运行环境") from exc


@contextmanager
def search_guard(*, exclusive: bool = True) -> Iterator[None]:
    """检索忙或模型损坏时保留显式错误，不跨模式降级。"""
    if not installed():
        raise SearchUnavailable("请先安装本地中文检索模型和依赖，或取消混合检索")
    if exclusive and not _LOCK.acquire(blocking=False):
        raise SearchUnavailable("本地检索正在计算，请稍后重试")
    try:
        check_cancellation()
        with _runtime_errors():
            yield
        check_cancellation()
    except (OperationCancelledError, SearchUnavailable):
        raise
    except (OSError, ImportError, sqlite3.Error, ValueError, RuntimeError) as exc:
        raise SearchUnavailable("本地混合检索失败，请检查模型和检索缓存") from exc
    finally:
        if exclusive:
            _LOCK.release()


def rank(query: str, documents: Iterable[tuple[str, str]], lexical: list[str]) -> list[str]:
    """只消费调用方已过滤的最新来源。查询和文档均不发送给外部模型。"""
    with search_guard():
        return fuse(lexical, _semantic(query, documents))
