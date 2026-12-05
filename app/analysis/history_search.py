# ruff: noqa: D100
from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import text
from sqlmodel import Session

from app.analysis.interaction_evidence import EventKind
from app.analysis.interaction_graph import Relation
from app.analysis.interaction_index import EDGE, EVENT, INDEX, MEMBERS, EventHit, EventRecord
from app.analysis.knowledge import MissingKnowledgeScope, scope_for
from app.analysis.source_history import REVISION_PREFIX
from app.analysis.transcription.vocabulary import search_terms
from app.recording.metadata import SessionMetadata, decode_metadata

ArchiveSource = Literal["archive", "database", "transcript"]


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


def catalog(db: Session) -> list[ArchiveSession]:
    """从现有媒体库读取来源；无主播账号的场次仍可按场次检索。"""
    rows = db.connection().exec_driver_sql(
        """SELECT s.id session_id,r.platform,m.value,
                  r.uploader_name name,json_extract(i.value,'$.origin') origin
             FROM recording_sessions s JOIN live_rooms r ON r.id=s.room_id
             LEFT JOIN app_settings m ON m.key='session_metadata:'||s.id
             LEFT JOIN app_settings i ON i.key=?||s.id ORDER BY s.id DESC""",
        (INDEX,),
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


_COLUMNS = "source_key UNINDEXED,body,actor,tokenize='trigram'"
_FIELDS = "key,json_extract(value,'$.event.text'),coalesce(json_extract(value,'$.event.actor'),'')"


def prepare_search(db: Session) -> str:
    """在连接的临时库内复用全文索引，源库有变动时从同一读取快照重建。"""
    conn = db.connection()
    table = "temp.archive_preview_fts"
    conn.exec_driver_sql("CREATE TEMP TABLE IF NOT EXISTS archive_index_state(version INTEGER, changes INTEGER)")
    version = conn.exec_driver_sql("PRAGMA main.data_version").scalar_one()
    if conn.exec_driver_sql(
        "SELECT 1 FROM temp.archive_index_state WHERE version=? AND changes=total_changes()", (version,)
    ).first():
        return table
    conn.exec_driver_sql(f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING fts5({_COLUMNS})")
    conn.exec_driver_sql(f"DELETE FROM {table}")
    conn.exec_driver_sql(f"INSERT INTO {table} SELECT {_FIELDS} FROM app_settings WHERE key GLOB ?", (EVENT + "*",))
    conn.exec_driver_sql("DELETE FROM temp.archive_index_state")
    conn.exec_driver_sql("INSERT INTO temp.archive_index_state VALUES (?,total_changes()+1)", (version,))
    return table


def search_archive(
    db: Session,
    query: str,
    *,
    session_id: int | None = None,
    platform: str | None = None,
    creator: str | None = None,
    kind: EventKind | None = None,
    source: ArchiveSource | None = None,
    relation: Relation | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    offset: int = 0,
    limit: int = 30,
) -> ArchivePage:
    """在最新发布的观察、有效字幕及已确认的关系上执行字面检索。"""
    if creator and not platform:
        raise InvalidArchiveQuery("按主播筛选时需要指定来源平台")
    if since and until and since >= until:
        raise InvalidArchiveQuery("结束时间必须晚于开始时间")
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
    if not terms:
        return page
    words = {w for group in terms.values() for w in group if len(w) >= 3}
    params = {
        "scope": json.dumps(terms),
        "members": MEMBERS,
        "event": EVENT,
        "edges": EDGE + "*",
        "revisions": REVISION_PREFIX,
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
        fulltext = f" OR (length(w.value)>=3 AND s.key IN (SELECT source_key FROM {table}(:match)))"
    # 先选已发布的成员，再核对现用字幕修订；转写撤回在重新生成互动索引前也立即生效。
    sql = f"""
        WITH heads AS (
            SELECT max(key) k FROM app_settings WHERE key GLOB (:revisions||'*')
             GROUP BY substr(key,1,length(key)-16)
        ), current_audio AS (
            SELECT CAST(substr(v.key,length(:revisions)+1) AS INTEGER) sid,json_extract(v.value,'$.id') rev
              FROM heads h JOIN app_settings v ON v.key=h.k WHERE json_extract(v.value,'$.kind')!='withdrawn'
        ), current_events AS (
            SELECT CAST(substr(m.key,length(:members)+1) AS INTEGER) sid,j.key eid,s.key,s.value,
                   coalesce(json_extract(s.value,'$.event.media_offset_at'),json_extract(s.value,'$.event.occurred'),
                            json_extract(s.value,'$.event.received')) stamp
              FROM app_settings m CROSS JOIN json_each(m.value) j JOIN app_settings s
                ON s.key=:event||substr(m.key,length(:members)+1)||':'||j.key||':'||j.value
             WHERE m.key GLOB (:members||'*')
               AND CAST(substr(m.key,length(:members)+1) AS INTEGER) IN (SELECT value FROM json_each(:registered))
               AND (json_extract(s.value,'$.event.kind')!='speech' OR EXISTS (
                   SELECT 1 FROM current_audio a WHERE a.sid=CAST(substr(m.key,length(:members)+1) AS INTEGER)
                     AND a.rev=json_extract(s.value,'$.event.revision')))
        ), observations AS (
            SELECT s.sid,s.eid,s.value record,s.stamp FROM current_events s JOIN json_each(:scope) g
                ON s.sid=CAST(g.key AS INTEGER)
             WHERE (:kind IS NULL OR json_extract(s.value,'$.event.kind')=:kind)
               AND (:source IS NULL OR json_extract(s.value,'$.event.source')=:source)
               AND (:q='' OR json_extract(s.value,'$.event.uid')=:q OR json_extract(s.value,'$.event.upstream')=:q
                    OR EXISTS (SELECT 1 FROM json_each(g.value) w WHERE
                        (length(w.value)<3 {fulltext}) AND
                        (instr(lower(json_extract(s.value,'$.event.text')),lower(w.value))>0 OR
                         instr(lower(json_extract(s.value,'$.event.actor')),lower(w.value))>0)))
        ), valid AS (
            SELECT * FROM observations o WHERE (:since IS NULL OR julianday(stamp)>=julianday(:since))
               AND (:until IS NULL OR julianday(stamp)<julianday(:until))
               AND (:relation IS NULL OR EXISTS (SELECT 1 FROM app_settings e
                   WHERE e.key GLOB :edges AND json_extract(e.value,'$.relation')=:relation
                     AND json_extract(e.value,'$.state')='confirmed'
                     AND (json_extract(e.value,'$.source')=o.eid OR json_extract(e.value,'$.target')=o.eid)
                     AND EXISTS (SELECT 1 FROM current_events peer WHERE peer.eid=CASE
                          WHEN json_extract(e.value,'$.source')=o.eid THEN json_extract(e.value,'$.target')
                          ELSE json_extract(e.value,'$.source') END)
                     AND NOT EXISTS (SELECT 1 FROM app_settings n WHERE n.key>e.key
                                     AND n.key<substr(e.key,1,length(e.key)-16)||'~')))
        ), grouped AS (
            SELECT eid,max(julianday(stamp)) latest,min(sid) sid,json_group_array(sid) copies FROM valid GROUP BY eid
        )
    """
    conn = db.connection()
    rows = conn.execute(
        text(
            sql
            + """, paged AS (
            SELECT * FROM grouped ORDER BY latest DESC,eid LIMIT :limit OFFSET :offset
        ) SELECT counts.n,p.sid,p.copies,v.record FROM (SELECT count(*) n FROM grouped) counts
          LEFT JOIN paged p ON true LEFT JOIN valid v ON v.eid=p.eid AND v.sid=p.sid ORDER BY p.latest DESC,p.eid"""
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
