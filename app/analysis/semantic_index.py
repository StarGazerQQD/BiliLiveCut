# ruff: noqa: D100
from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import ExitStack, closing
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, NamedTuple

from filelock import FileLock
from sqlalchemy import text

from app.analysis import hybrid
from app.analysis.interaction_index import CURRENT_AUDIO
from app.analysis.knowledge import REVISION
from app.analysis.source_history import REVISION_PREFIX
from app.analysis.vector_store import Manifest, Writer, checked, current, directory, opened
from app.core.cancellation import check_cancellation
from app.db.search_epochs import ensure_epoch, epoch
from app.db.session import get_session

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from typing import BinaryIO


class Part(NamedTuple):
    """库内来源键包含知识修订或事件副本和内容摘要。"""

    key: str
    scope: str
    ordinal: int
    text: str


def _parts() -> Generator[Part, None, None]:
    with get_session() as db:
        conn = db.connection()
        rows = conn.execute(
            text("""
            SELECT s.key, json_array(json_extract(value,'$.scope.kind'),json_extract(value,'$.scope.key'),
                json_extract(value,'$.statement.effective_from'),json_extract(value,'$.statement.effective_until')),
                json_extract(value,'$.statement.topic') || ' ' || json_extract(value,'$.statement.body')
            FROM app_settings s WHERE s.key GLOB :prefix
            AND NOT EXISTS (SELECT 1 FROM app_settings n
                    WHERE n.key>s.key AND n.key<substr(s.key,1,length(s.key)-16)||'~')
            AND json_extract(value,'$.decision')!='withdrawn' ORDER BY s.key"""),
            {"prefix": REVISION + "*"},
        )
        for key, scope, body in rows:
            for i, (_, chunk) in enumerate(hybrid._chunks([(key, body)])):
                yield Part(key, scope, i, chunk)
        events = conn.execute(
            text(f"""
            WITH {CURRENT_AUDIO}
            SELECT e.event_id,e.session_id,e.digest,e.actor,e.body_text
              FROM interaction_members m JOIN interaction_events e
                ON e.session_id=m.session_id AND e.event_id=m.event_id AND m.digest=e.digest
             WHERE m.active=1 AND (e.kind!='speech' OR EXISTS (
                SELECT 1 FROM current_audio a WHERE a.sid=e.session_id AND a.rev=e.revision))
             ORDER BY e.event_id,e.session_id"""),
            {"revision_glob": REVISION_PREFIX + "*", "revisions": REVISION_PREFIX},
        )
        for eid, sid, digest, actor, body in events:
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
    token = ensure_epoch()
    root = directory(token.library)
    root.mkdir(exist_ok=True, parents=True)
    with FileLock(str(checked(root, "writer.lock")), timeout=0), ExitStack() as stack:
        last = current(root, token.library)
        if last and last.revision == token.revision:
            return last
        old = stack.enter_context(opened(root, last)) if last else None
        writer = Writer(root, token, old)
        published = False
        try:
            _write(writer)
            with get_session() as db:
                if epoch(db) != token:
                    raise hybrid.SearchUnavailable("构建期间来源发生变化，等待重新索引")
            result = writer.publish()
            published = True
            return result
        finally:
            if not published:
                for suffix in (".db", ".f32", ".tmp"):
                    checked(root, writer.generation + suffix).unlink(missing_ok=True)
