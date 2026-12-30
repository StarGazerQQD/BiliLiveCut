# ruff: noqa: D100
from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import closing, nullcontext
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, NamedTuple

from filelock import FileLock
from sqlalchemy import text

from app.analysis import hybrid
from app.analysis.index_maintenance import collect, mark, reusable
from app.analysis.interaction_index import CURRENT_AUDIO
from app.analysis.knowledge import REVISION
from app.analysis.source_history import REVISION_PREFIX
from app.analysis.vector_store import Manifest, Writer, checked, directory, opened
from app.core.cancellation import check_cancellation
from app.db.search_epochs import ensure_epoch, epoch
from app.db.session import get_session
from app.models.optional_assets import bge_directory, verify_bge

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from typing import BinaryIO


class SourceChanged(hybrid.SearchUnavailable):
    """已保存可复用分块，需针对新水位立即再构建。"""


class Part(NamedTuple):
    """库内来源键包含知识修订或事件副本和内容摘要。"""

    key: str
    scope: str
    ordinal: int
    text: str


def _parts() -> Generator[Part, None, None]:
    # 取完一页即释放主库读事务，避免长时间推理阻碍 WAL 检查点。
    after = ""
    while True:
        with get_session() as db:
            rows = (
                db.connection()
                .execute(
                    text("""
            SELECT s.key, json_array(json_extract(value,'$.scope.kind'),json_extract(value,'$.scope.key'),
                json_extract(value,'$.statement.effective_from'),json_extract(value,'$.statement.effective_until')),
                coalesce(json_extract(value,'$.statement.topic'),json_extract(value,'$.title'),'') ||
                ' ' || coalesce(json_extract(value,'$.statement.body'),json_extract(value,'$.body'),'')
            FROM app_settings s WHERE s.key GLOB :prefix
            AND NOT EXISTS (SELECT 1 FROM app_settings n
                    WHERE n.key>s.key AND n.key<substr(s.key,1,length(s.key)-16)||'~')
            AND s.key>:after AND json_extract(value,'$.decision')!='withdrawn' ORDER BY s.key LIMIT 2048"""),
                    {"prefix": REVISION + "*", "after": after},
                )
                .all()
            )
        if not rows:
            break
        after = rows[-1][0]
        for key, scope, body in rows:
            for i, (_, chunk) in enumerate(hybrid._chunks([(key, body)])):
                yield Part(key, scope, i, chunk)
    with get_session() as db:
        audio = {
            (sid, revision)
            for sid, revision in db.connection().execute(
                text(f"WITH {CURRENT_AUDIO} SELECT sid,rev FROM current_audio"),
                {"revision_glob": REVISION_PREFIX + "*", "revisions": REVISION_PREFIX},
            )
        }
    position = 0
    while True:
        with get_session() as db:
            events = (
                db.connection()
                .execute(
                    text("""
            SELECT e.event_id,e.session_id,e.digest,e.actor,e.body_text,e.kind,e.revision,e.id
              FROM interaction_events e CROSS JOIN interaction_members m
                ON e.session_id=m.session_id AND e.event_id=m.event_id AND m.digest=e.digest
             WHERE e.id>:after AND m.active=1
             ORDER BY e.id LIMIT 2048"""),
                    {"after": position},
                )
                .all()
            )
        if not events:
            break
        position = events[-1][-1]
        for eid, sid, digest, actor, body, kind, revision, _ in events:
            if kind == "speech" and (sid, revision) not in audio:
                continue
            key = f"{eid}:{sid}:{digest}"
            for i, (_, chunk) in enumerate(hybrid._chunks([(key, (actor or "") + " " + (body or ""))])):
                yield Part(key, str(sid), i, chunk)


def _slots(db: sqlite3.Connection, digests: list[bytes]) -> dict[bytes, int]:
    if not digests:
        return {}
    return dict(
        db.execute("SELECT digest,slot FROM vectors WHERE digest IN (" + ",".join("?" for _ in digests) + ")", digests)
    )


def _append(
    writer: Writer,
    db: sqlite3.Connection,
    stream: BinaryIO,
    batch: list[Part],
    encode: Callable[[list[str]], list[bytes]],
) -> None:
    keys = [hashlib.sha256(p.text.encode()).digest() for p in batch]
    slots = _slots(db, keys)
    missing = {k: p.text for k, p in zip(keys, batch, strict=True) if k not in slots}
    prior = _slots(writer.old.db, list(missing)) if writer.old else {}
    pending = [k for k in missing if k not in prior]
    fresh = {}
    for i in range(0, len(pending), 8):
        subset = pending[i : i + 8]
        values = encode([missing[k] for k in subset])
        fresh.update(zip(subset, values, strict=True))
    for k in missing:
        value = writer.old.row(prior[k]) if writer.old and k in prior else fresh[k]
        slots[k] = writer.count
        stream.write(value)
        writer.count += 1
    writer.encoded += len(fresh)
    db.executemany("INSERT INTO vectors VALUES (?,?)", ((k, slots[k]) for k in missing))
    db.executemany(
        "INSERT INTO parts VALUES (?,?,?,?)",
        ((part.key, part.ordinal, slots[k], part.scope) for part, k in zip(batch, keys, strict=True)),
    )


def _write(writer: Writer) -> None:
    check_cancellation()
    encode = partial(hybrid.encode, hybrid.local_engine())
    with writer.data.open("xb") as stream, closing(sqlite3.connect(writer.mapping)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("CREATE TABLE vectors(digest BLOB PRIMARY KEY,slot INTEGER NOT NULL) WITHOUT ROWID")
        db.execute(
            "CREATE TABLE parts(source TEXT,chunk INTEGER,slot INTEGER NOT NULL,scope TEXT NOT NULL,"
            "PRIMARY KEY(source,chunk)) WITHOUT ROWID"
        )
        with closing(_parts()) as parts, db:
            while batch := list(islice(parts, 256)):
                check_cancellation()
                _append(writer, db, stream, batch, encode)
        stream.flush()
        os.fsync(stream.fileno())
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("派生索引一致性检查失败")


def build_index() -> Manifest:
    """由后台执行。跨进程单写者，按内容复用旧代分块，未完成的文件不可见。"""
    check_cancellation()
    verify_bge(bge_directory())
    token = ensure_epoch()
    check_cancellation()
    root = directory(token.library)
    root.mkdir(exist_ok=True, parents=True)
    with FileLock(str(checked(root, "writer.lock")), timeout=0):
        last = reusable(root, token.library)
        pending_path = checked(root, "pending.json")
        if last and last.revision == token.revision:
            pending_path.unlink(missing_ok=True)
            collect(root, token.library, {last.generation})
            return last
        prior = reusable(root, token.library, pending=True) or last
        keep = {item.generation for item in (last, prior) if item}
        collect(root, token.library, keep)
        try:
            with opened(root, prior) if prior else nullcontext(None) as old:
                writer = Writer(root, token, old)
                mark(root, writer.generation, token.library)
                _write(writer)
                keep.add(writer.generation)
            check_cancellation()
            with get_session() as db:
                changed = epoch(db) != token
            # 变更期间生成的分块只能按内容复用，绝不作为查询入口。
            result = writer.publish(pending=changed)
            keep = {result.generation}
            if changed:
                if last:
                    keep.add(last.generation)
                raise SourceChanged("构建期间来源发生变化，等待重新索引")
            return result
        finally:
            collect(root, token.library, keep)
