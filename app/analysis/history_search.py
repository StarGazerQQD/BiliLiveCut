# ruff: noqa: D100
from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import text
from sqlmodel import Session

from app.analysis import vector_search
from app.analysis.hybrid import SearchUnavailable, rank
from app.analysis.interaction_evidence import EventKind
from app.analysis.interaction_graph import Relation
from app.analysis.interaction_index import CURRENT_AUDIO, EventHit, EventRecord
from app.analysis.knowledge import MissingKnowledgeScope, scope_for
from app.analysis.source_history import REVISION_PREFIX
from app.analysis.transcription.vocabulary import search_terms
from app.db.import_records import STAGED_SESSIONS
from app.db.search_epochs import Epoch, lexical_revision
from app.db.session import search_connection
from app.recording.metadata import SessionMetadata, decode_metadata

ArchiveSource = Literal["archive", "database", "transcript"]
FtsDocType = Literal["interaction_event", "transcript", "danmaku", "knowledge"]
FTS_TABLE_NAME = "fts_search_index"


class InvalidArchiveQuery(ValueError):
    """检索条件互相冲突或包含不支持的字符。"""


class ArchiveSession(BaseModel):
    """本机场次及来源平台确认过的主播身份。"""

    session_id: int
    platform: str
    creator: str | None
    name: str | None
    indexed: bool


class ArchiveHit(BaseModel):
    """同一事件只列一项，保留符合筛选条件的本机副本。"""

    hit: EventHit
    sessions: list[int]


class ArchivePage(BaseModel):
    """总数按原始事件身份计，空结果支持明确弃答。"""

    items: list[ArchiveHit]
    total: int
    indexed_sessions: int
    pending_sessions: int
    _search_epoch: Epoch | None = None

    def verify_current(self) -> None:
        """定位原片后再次检查访问范围，水位不进入响应。"""
        vector_search.verify(self._search_epoch)


class FtsDocumentHit(BaseModel):
    """统一持久化 FTS5 索引（转写 / 弹幕 / 互动事件 / 知识库）命中项。"""

    doc_type: str
    source_key: str
    session_id: str
    body: str
    actor: str


def catalog(db: Session) -> list[ArchiveSession]:
    """从现有媒体库与关系索引表读取来源；无主播账号的场次仍可按场次检索。"""
    rows = db.connection().exec_driver_sql(
        """SELECT s.id session_id, r.platform, m.value,
                  r.uploader_name name, i.origin origin
             FROM recording_sessions s JOIN live_rooms r ON r.id = s.room_id
             LEFT JOIN app_settings m ON m.key = 'session_metadata:' || s.id
             LEFT JOIN interaction_index_states i ON i.session_id = s.id
            ORDER BY s.id DESC"""
    )
    sessions = []
    for sid, platform, raw, name, origin in rows:
        meta = decode_metadata(f"session_metadata:{sid}", raw, SessionMetadata)
        try:
            indexed = bool(origin and origin == scope_for(db, "session", sid, "").key)
        except MissingKnowledgeScope:
            indexed = False
        sessions.append(
            ArchiveSession(
                session_id=sid,
                platform=platform,
                creator=meta.uploader_id if meta else None,
                name=name,
                indexed=indexed,
            )
        )
    return sessions


def prepare_search(db: Session) -> str:
    """返回由 SQLite 触发器实时维护的持久化 FTS5 虚拟表名（消除临时表全表删除重建）。"""
    _ = db
    return FTS_TABLE_NAME


def fts_search_documents(
    db: Session,
    query: str,
    *,
    doc_type: FtsDocType | None = None,
    session_id: int | None = None,
    limit: int = 50,
) -> list[FtsDocumentHit]:
    """在持久化 FTS5 trigram 虚拟表上直接执行转写、弹幕、互动事件或知识库全文检索。"""
    cleaned = query.strip()
    if "\x00" in cleaned:
        raise InvalidArchiveQuery("检索词不能包含空字符")
    if not cleaned:
        return []
    safe_limit = max(1, min(int(limit), 200))
    conn = search_connection(db)
    if len(cleaned) >= 3:
        escaped = '"' + cleaned.replace('"', '""') + '"'
        sql = f"""
            SELECT doc_type, source_key, session_id, body, actor
              FROM {FTS_TABLE_NAME}(:match)
             WHERE (:doc_type IS NULL OR doc_type = :doc_type)
               AND (:sid IS NULL OR session_id = :sid)
               AND (doc_type != 'danmaku' OR CAST(session_id AS INTEGER) NOT IN ({STAGED_SESSIONS}))
             ORDER BY rank
             LIMIT :limit
        """
        rows = conn.execute(
            text(sql),
            {
                "match": escaped,
                "doc_type": doc_type,
                "sid": str(session_id) if session_id is not None else None,
                "limit": safe_limit,
            },
        ).fetchall()
    else:
        sql = f"""
            SELECT doc_type, source_key, session_id, body, actor
              FROM {FTS_TABLE_NAME}
             WHERE (:doc_type IS NULL OR doc_type = :doc_type)
               AND (:sid IS NULL OR session_id = :sid)
               AND (doc_type != 'danmaku' OR CAST(session_id AS INTEGER) NOT IN ({STAGED_SESSIONS}))
               AND (instr(blc_casefold(body), blc_casefold(:q)) > 0 OR instr(blc_casefold(actor), blc_casefold(:q)) > 0)
             LIMIT :limit
        """
        rows = conn.execute(
            text(sql),
            {
                "q": cleaned,
                "doc_type": doc_type,
                "sid": str(session_id) if session_id is not None else None,
                "limit": safe_limit,
            },
        ).fetchall()
    return [
        FtsDocumentHit(
            doc_type=str(r[0]),
            source_key=str(r[1]),
            session_id=str(r[2]),
            body=str(r[3]),
            actor=str(r[4]),
        )
        for r in rows
    ]


def search_archive(
    db: Session,
    query: str,
    *,
    actor: str = "local-admin",
    session_id: int | None = None,
    platform: str | None = None,
    creator: str | None = None,
    kind: EventKind | None = None,
    source: ArchiveSource | None = None,
    relation: Relation | None = None,
    hybrid: bool = False,
    since: datetime | None = None,
    until: datetime | None = None,
    offset: int = 0,
    limit: int = 30,
) -> ArchivePage:
    """在最新发布的观察、有效字幕及已确认的关系上结合关系索引与持久化 FTS5 执行检索。"""
    if creator and not platform:
        raise InvalidArchiveQuery("按主播筛选时需要指定来源平台")
    if since and until and since >= until:
        raise InvalidArchiveQuery("结束时间必须晚于开始时间")
    token = vector_search.snapshot(db) if hybrid and query.strip() else None
    sessions = catalog(db)
    scope = [
        s
        for s in sessions
        if (session_id is None or s.session_id == session_id)
        and (not platform or platform == s.platform)
        and (not creator or s.creator == creator)
    ]
    q = query.strip()
    if "\x00" in q:
        raise InvalidArchiveQuery("检索词不能包含空字符")
    terms = {str(s.session_id): search_terms(db, s.session_id, q) for s in scope if s.indexed}
    page = ArchivePage(items=[], total=0, indexed_sessions=len(terms), pending_sessions=len(scope) - len(terms))
    page._search_epoch = token
    if not terms:
        page.verify_current()
        return page
    words = {w for group in terms.values() for w in group if len(w) >= 3}
    params: dict[str, object] = {
        "scope": json.dumps(terms),
        "revisions": REVISION_PREFIX,
        "revision_glob": REVISION_PREFIX + "*",
        "kind": kind,
        "source": source,
        "relation": relation,
        "q": q,
        "registered": json.dumps([s.session_id for s in sessions if s.indexed]),
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "limit": limit,
        "offset": offset,
    }
    fulltext = ""
    if words:
        table = prepare_search(db)
        params["match"] = " OR ".join('"' + w.replace('"', '""') + '"' for w in sorted(words))
        fulltext = (
            f" OR (length(w.value) >= 3 AND CAST(e.id AS TEXT) IN ("
            f"SELECT source_key FROM {table}(:match) WHERE doc_type='interaction_event'))"
        )

    def statement(*, by_key: bool = False) -> str:
        # 只在回表时限制观察项。已确认关系的另一端仍可在全部已登记来源中核验。
        selection = "e.eid IN (SELECT value FROM json_each(:hits)) AND " if by_key else ""
        materialization = "NOT MATERIALIZED" if by_key else ""
        return f"""
        WITH {CURRENT_AUDIO}, current_events AS {materialization} (
            SELECT m.session_id sid,
                   m.event_id eid,
                   e.id row_id,
                   e.digest digest,
                   e.kind kind,
                   e.source source,
                   e.actor actor,
                   e.uid uid,
                   e.upstream upstream,
                   e.body_text body_text,
                   e.record_json record_json,
                   NULLIF(e.stamp, '') stamp
              FROM interaction_members m
              JOIN interaction_events e
                ON e.session_id = m.session_id AND e.event_id = m.event_id AND e.digest = m.digest
             WHERE m.active = 1
               AND m.session_id IN (SELECT value FROM json_each(:registered))
               AND (e.kind != 'speech' OR EXISTS (
                   SELECT 1 FROM current_audio a WHERE a.sid = m.session_id AND a.rev = e.revision))
        ), observations AS (
            SELECT e.sid, e.eid, e.record_json record, e.stamp, e.row_id, e.body_text, e.actor, e.digest
              FROM current_events e
              JOIN json_each(:scope) g ON e.sid = CAST(g.key AS INTEGER)
             WHERE {selection}(:kind IS NULL OR e.kind = :kind)
               AND (:source IS NULL OR e.source = :source)
               AND (:q = '' OR e.uid = :q OR e.upstream = :q
                    OR EXISTS (SELECT 1 FROM json_each(g.value) w WHERE
                        (length(w.value) < 3 {fulltext.replace("e.id", "e.row_id")}) AND
                        (instr(blc_casefold(e.body_text), blc_casefold(w.value)) > 0 OR
                         instr(blc_casefold(e.actor), blc_casefold(w.value)) > 0)))
        ), valid AS (
            SELECT * FROM observations o WHERE (:since IS NULL OR julianday(stamp) >= julianday(:since))
               AND (:until IS NULL OR julianday(stamp) < julianday(:until))
               AND (:relation IS NULL OR EXISTS (
                   SELECT 1 FROM interaction_edges ed
                    WHERE ed.is_latest = 1
                      AND ed.relation = :relation
                      AND ed.state = 'confirmed'
                      AND (ed.source_event_id = o.eid OR ed.target_event_id = o.eid)
                      AND EXISTS (SELECT 1 FROM current_events peer WHERE peer.eid = CASE
                           WHEN ed.source_event_id = o.eid THEN ed.target_event_id
                           ELSE ed.source_event_id END)))
        ), grouped AS (
            SELECT eid, max(julianday(stamp)) latest, min(sid) sid, json_group_array(sid) copies FROM valid GROUP BY eid
        )
    """

    sql = statement()
    conn = search_connection(db)
    if hybrid and q:
        # 字面检索沿用原作用域及别名校验；向量检索只放宽词面，不放宽其他条件。
        order = (
            """LEFT JOIN (
                   SELECT source_key, rank FROM fts_search_index(:match)
                    WHERE doc_type='interaction_event' LIMIT -1
               ) f ON f.source_key=CAST(v.row_id AS TEXT) ORDER BY f.rank IS NULL, f.rank,"""
            if words
            else "ORDER BY "
        )

        def lexical() -> list[str]:
            return list(
                conn.execute(
                    text(sql + "SELECT v.eid FROM valid v " + order + " julianday(v.stamp) DESC,v.eid"), params
                ).scalars()
            )

        expanded = params | {"q": ""}
        if token is not None:
            hits, page.total = vector_search.indexed(
                token,
                q,
                lambda: conn.execute(
                    text(sql + "SELECT eid||':'||sid||':'||digest FROM valid ORDER BY eid,sid"), expanded
                ).scalars(),
                lexical,
                history=True,
                lexical_version=lexical_revision(db) if words else None,
                filters=sql + order,
                args=params | {"actor": actor, "platform": platform, "creator": creator, "session_id": session_id},
                offset=offset,
                limit=limit,
            )
        else:
            documents = conn.execute(text(sql + "SELECT eid,body_text,actor FROM valid ORDER BY eid,sid"), expanded)
            keys = rank(q, ((eid, (actor or "") + " " + (body or "")) for eid, body, actor in documents), lexical())
            hits, page.total = keys[offset : offset + limit], len(keys)
        expanded["hits"] = json.dumps(hits)
        for sid, copies, record in conn.execute(
            text(
                statement(by_key=True)
                + """
            SELECT g.sid,g.copies,v.record FROM json_each(:hits) h JOIN grouped g ON g.eid=h.value
            JOIN valid v ON v.eid=g.eid AND v.sid=g.sid ORDER BY h.key"""
            ),
            expanded,
        ):
            page.items.append(
                ArchiveHit(
                    hit=EventHit(session_id=sid, record=EventRecord.model_validate_json(record)),
                    sessions=sorted(json.loads(copies)),
                )
            )
        page.verify_current()
        if len(page.items) != len(hits):
            raise SearchUnavailable("历史来源发生变化，请重新检索")
        return page
    rows = conn.execute(
        text(
            sql
            + """, paged AS (
            SELECT * FROM grouped ORDER BY latest DESC, eid LIMIT :limit OFFSET :offset
        ) SELECT counts.n, p.sid, p.copies, v.record FROM (SELECT count(*) n FROM grouped) counts
          LEFT JOIN paged p ON true LEFT JOIN valid v ON v.eid = p.eid AND v.sid = p.sid
         ORDER BY p.latest DESC, p.eid"""
        ),
        params,
    )
    for count, sid, copies, record in rows:
        page.total = count
        if sid is not None:
            page.items.append(
                ArchiveHit(
                    hit=EventHit(session_id=sid, record=EventRecord.model_validate_json(record)),
                    sessions=sorted(json.loads(copies)),
                )
            )
    return page
