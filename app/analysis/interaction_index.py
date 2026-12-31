# ruff: noqa: D100
from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import islice
from typing import Literal

from pydantic import AwareDatetime, BaseModel
from sqlalchemy import text
from sqlmodel import Session, select

from app.analysis.interaction_evidence import EventKind, Interaction, archive_events, speech_events
from app.analysis.knowledge import KnowledgeConflict, MissingKnowledgeScope, scope_for, stable_id
from app.analysis.session_coverage import session_asr_coverage
from app.analysis.source_history import REVISION_PREFIX, ensure_history, source_address
from app.analysis.timeline import datetime_epoch
from app.db.entities import (
    AppSetting,
    Danmaku,
    DanmakuType,
    InteractionIndexStateRow,
    LiveRoom,
    RawSegment,
    RecordingSession,
    Transcript,
)
from app.db.notifications import log_after_commit
from app.db.search_epochs import notify_sources
from app.db.session import get_session, search_connection
from app.plugins.live_source import SourceError
from app.recording.source_location import message_clocks, session_maps
from app.sources.rooms import room_source

INDEX = "interaction:v1:index:"
EVENT = "interaction:v1:event:"
EDGE = "interaction:v1:edge:"
MEMBERS = "interaction:v1:members:"


class IndexState(BaseModel):
    """一次完整读取的来源范围，空场次、转写未覆盖和档案缺失分别记录。"""

    origin: str
    community: str
    indexed_at: AwareDatetime
    archive: Literal["available", "missing"]
    covered: int
    total_segments: int
    missing_sequences: list[int]
    observations: int
    database_observations: int = 0
    events: int


class EventRecord(BaseModel):
    """保留已被新快照替代的内容，允许从原有关系回看。"""

    event: Interaction
    community: str
    active: bool = True


class EventHit(BaseModel):
    """当前媒体库中的可寻址事件。"""

    session_id: int
    record: EventRecord


class EventPage(BaseModel):
    """按用户选定的场次、类型与关键词分页。"""

    index: IndexState | None
    items: list[EventHit]
    total: int


def event_stamp_iso(event: Interaction) -> str:
    """提取事件用于时间排序与范围检索的规范 ISO 时间戳。"""
    chosen = event.media_offset_at or event.occurred or event.received
    return chosen.isoformat() if chosen is not None else ""


def build_event_row_params(
    session_id: int,
    record: EventRecord,
    *,
    record_json: str | None = None,
    digest: str | None = None,
) -> tuple[int, str, str, str, str, str, str, str, str, str, int | None, float | None, str, str]:
    """将 ``EventRecord`` 提取为 ``interaction_events`` 关系行的列元组。"""
    raw_json = record.model_dump_json() if record_json is None else record_json
    row_digest = stable_id(raw_json) if digest is None else digest
    ev = record.event
    return (
        session_id,
        ev.id,
        row_digest,
        ev.kind,
        ev.source,
        ev.actor or "",
        ev.uid or "",
        ev.upstream or "",
        ev.revision or "",
        event_stamp_iso(ev),
        ev.record,
        ev.offset,
        ev.text or "",
        raw_json,
    )


def index_state(db: Session, sid: int) -> IndexState | None:
    """读取该场次上一次成功建立的索引。"""
    row = db.get(InteractionIndexStateRow, sid)
    if row is not None:
        return IndexState.model_validate_json(row.state_json)
    legacy = db.get(AppSetting, f"{INDEX}{sid}")
    return IndexState.model_validate_json(legacy.value) if legacy else None


def current_index(db: Session, sid: int) -> IndexState | None:
    """只向当前查询提供同一原始场次发布的快照。"""
    state = index_state(db, sid)
    if state is not None:
        try:
            if state.origin == scope_for(db, "session", sid, "").key:
                return state
        except MissingKnowledgeScope:
            return None
    return None


_REVISION_FIELDS = (
    "id",
    "previous",
    "address.library",
    "address.session_key",
    "address.segment",
    "kind",
    "text",
    "base_text",
    "words_json",
    "actor",
    "engine",
    "model_id",
    "model_revision",
)
_REVISION_PATHS = ",".join(f"'$.{field}'" for field in _REVISION_FIELDS)
CURRENT_AUDIO = f"""heads AS (
    SELECT max(key) k FROM app_settings WHERE key GLOB :revision_glob
     GROUP BY substr(key,1,length(key)-16)
), successors AS MATERIALIZED (
    SELECT json_extract(value,'$.previous') previous,
           substr(key,1,length(key)-16)||printf('%016d',CAST(substr(key,-16) AS INTEGER)-1) parent_key
      FROM app_settings WHERE key GLOB (:revisions||'*') AND json_extract(value,'$.previous') IS NOT NULL
), current_audio AS (
    SELECT CAST(substr(v.key,length(:revisions)+1) AS INTEGER) sid,json_extract(v.value,'$.id') rev
      FROM heads h JOIN app_settings v ON v.key=h.k WHERE json_extract(v.value,'$.kind')!='withdrawn'
       AND NOT EXISTS (SELECT 1 FROM successors n JOIN app_settings p ON p.key=n.parent_key
                        WHERE n.previous=json_extract(v.value,'$.id')
                        AND json_extract(p.value,{_REVISION_PATHS})=json_extract(v.value,{_REVISION_PATHS})
                        AND json_extract(v.value,'$.address.library') IS NOT NULL
                        AND json_extract(v.value,'$.address.session_key') IS NOT NULL)
)"""


def _scope_params(sid: int) -> dict[str, str | int]:
    return {
        "sid": sid,
        "revisions": REVISION_PREFIX,
        "revision_glob": f"{REVISION_PREFIX}{sid}:*",
    }


def _scope(db: Session, sid: int) -> tuple[str, str]:
    origin = scope_for(db, "session", sid, "", initialize=True).key
    try:
        scope = scope_for(db, "creator", sid, "")
    except ValueError:
        try:
            scope = scope_for(db, "room", sid, "")
        except (ValueError, SourceError):
            return origin, stable_id("session", origin)
    return origin, stable_id(scope.kind, scope.key)


def _archive_room(db: Session, session: RecordingSession) -> tuple[str, str] | None:
    room = db.get(LiveRoom, session.room_id)
    if room is None:
        return None
    if room.platform == "bilibili" and room.room_id is not None:
        return room.platform, str(room.room_id)
    if not db.get(AppSetting, f"source_room:{room.id}"):
        return None
    source = room_source(room, db)
    return source.platform, source.source_id


def _database_events(db: Session, sid: int, origin: str) -> Iterator[Interaction]:
    media = session_maps(db, [sid]).get(sid)
    if media is None:
        return
    kinds: dict[str, EventKind] = {
        DanmakuType.DANMAKU: "chat",
        DanmakuType.GIFT: "gift",
        DanmakuType.SUPERCHAT: "sc",
        DanmakuType.GUARD: "guard",
    }
    rows = db.exec(select(Danmaku).where(Danmaku.session_id == sid, Danmaku.msg_type.in_(kinds)).order_by(Danmaku.id))
    for chunk in rows.partitions(256):
        clocks = message_clocks(db, [row.id for row in chunk if row.id is not None])
        for row in chunk:
            assert row.id is not None
            location = media.comment_metadata(row, clocks.get(row.id))
            yield Interaction(
                id=stable_id(origin, "database", location.evidence_id),
                kind=kinds[row.msg_type],
                source="database",
                text=row.content or "",
                actor=row.user,
                occurred=location.occurred_at,
                received=location.collected_at,
                media_offset_at=(
                    row.ts.replace(tzinfo=row.ts.tzinfo or UTC).astimezone(UTC) if media.platform == "local" else None
                ),
            )


def _membership(db: Session, sid: int) -> dict[str, tuple[str, bool]]:
    rows = (
        db.connection()
        .exec_driver_sql(
            "SELECT event_id, digest, active FROM interaction_members WHERE session_id = ?",
            (sid,),
        )
        .fetchall()
    )
    if rows:
        return {str(eid): (str(digest), bool(active)) for eid, digest, active in rows}
    legacy = db.get(AppSetting, f"{MEMBERS}{sid}")
    if legacy:
        parsed = json.loads(legacy.value)
        return {str(eid): (str(dig).lstrip("~"), not str(dig).startswith("~")) for eid, dig in parsed.items()}
    return {}


def _latest_keys(db: Session, sid: int) -> set[str]:
    prefix = f"{REVISION_PREFIX}{sid}:"
    return set(
        db.connection()
        .exec_driver_sql(
            "SELECT max(key) FROM app_settings WHERE key GLOB ? GROUP BY substr(key,1,length(key)-16)", (prefix + "*",)
        )
        .scalars()
    )


def refresh(sid: int) -> IndexState:
    """先在写事务之外读取完整弹幕并分批写入事件表，再原子更新索引状态与活跃成员关系。"""
    with get_session(operation="interaction_identity") as db:
        session = db.get(RecordingSession, sid)
        if session is None:
            raise KeyError(sid)
        origin, community = _scope(db, sid)
        before = index_state(db, sid)
        room = _archive_room(db, session)
        same_origin = before is not None and before.origin == origin
        prior = _membership(db, sid) if same_origin else {}
    try:
        fresh = archive_events(sid, origin, room)
        archive: Literal["available", "missing"] = "available"
    except FileNotFoundError:
        fresh, archive = {}, "missing"
    observations = sum(e.receipts for e in fresh.values())
    database_observations = 0
    with get_session() as db:
        if archive == "missing":
            if same_origin and before and (before.archive == "available" or before.observations):
                for record in active_records(db, sid):
                    if record.event.source == "archive":
                        fresh[record.event.id] = record.event
                observations = sum(e.receipts for e in fresh.values())
            if not observations:
                fresh.update((e.id, e) for e in _database_events(db, sid, origin))
                database_observations = len(fresh)
        ids = db.exec(
            select(Transcript.id)
            .join(RawSegment, Transcript.segment_id == RawSegment.id)
            .where(RawSegment.session_id == sid)
        ).all()
        coverage = session_asr_coverage(db, sid)
        revisions_before = _latest_keys(db, sid)
    expected = {k[:-16]: k for k in revisions_before}
    for tid in ids:
        with get_session(operation="interaction_transcript") as db:
            transcript = db.get(Transcript, tid)
            if transcript is None:
                continue
            segment = db.get(RawSegment, transcript.segment_id)
            revisions = ensure_history(db, transcript) if segment is not None and segment.session_id == sid else []
            if segment is not None and revisions:
                current_address = source_address(db, segment)
                saved = revisions[-1].address
                if (saved.library, saved.session_key, saved.segment) != (
                    current_address.library,
                    current_address.session_key,
                    current_address.segment,
                ):
                    continue
        if segment is not None and revisions:
            prefix = f"{REVISION_PREFIX}{sid}:{segment.id}:"
            expected[prefix] = f"{prefix}{revisions[-1].sequence:016d}"
            fresh.update((event.id, event) for event in speech_events(segment, transcript, revisions[-1], origin))

    state = IndexState(
        origin=origin,
        community=community,
        indexed_at=datetime.now(UTC),
        archive=archive,
        covered=coverage["covered_segments"],
        total_segments=coverage["total_segments"],
        missing_sequences=[row["sequence"] for row in coverage["missing"]],
        observations=observations,
        database_observations=database_observations,
        events=len(fresh),
    )

    next_members: dict[str, tuple[str, bool]] = {eid: (digest, False) for eid, (digest, _was_active) in prior.items()}
    pending = iter(fresh.items())
    while chunk := list(islice(pending, 128)):
        event_rows = []
        for eid, event in chunk:
            rec = EventRecord(event=event, community=community)
            raw_json = rec.model_dump_json()
            digest = stable_id(raw_json)
            prev_entry = next_members.get(eid)
            if prev_entry is None or prev_entry[0] != digest:
                event_rows.append(build_event_row_params(sid, rec, record_json=raw_json, digest=digest))
            next_members[eid] = (digest, True)
        if event_rows:
            with get_session(operation="interaction_stage") as db:
                db.connection().exec_driver_sql(
                    """INSERT INTO interaction_events(
                           session_id, event_id, digest, kind, source, actor, uid, upstream,
                           revision, stamp, record_ord, offset_ord, body_text, record_json
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(session_id, event_id, digest) DO NOTHING""",
                    event_rows,
                )

    member_upserts = [(sid, eid, digest, int(is_active)) for eid, (digest, is_active) in next_members.items()]
    with get_session(operation="interaction_index") as db:
        conn = db.connection()
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        current = db.get(RecordingSession, sid)
        if (
            current is None
            or _archive_room(db, current) != room
            or index_state(db, sid) != before
            or _scope(db, sid) != (origin, community)
            or _latest_keys(db, sid) != set(expected.values())
        ):
            raise KnowledgeConflict("场次归属或互动索引已更新，请重新读取")
        if not same_origin:
            conn.exec_driver_sql("DELETE FROM interaction_members WHERE session_id = ?", (sid,))
        if member_upserts:
            conn.exec_driver_sql(
                """INSERT INTO interaction_members(session_id, event_id, digest, active)
                   VALUES(?,?,?,?)
                   ON CONFLICT(session_id, event_id)
                   DO UPDATE SET digest=excluded.digest, active=excluded.active""",
                member_upserts,
            )
        conn.exec_driver_sql(
            """INSERT INTO interaction_index_states(session_id, origin, community, state_json, updated_at)
               VALUES(?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(session_id) DO UPDATE SET
                   origin=excluded.origin,
                   community=excluded.community,
                   state_json=excluded.state_json,
                   updated_at=excluded.updated_at""",
            (sid, origin, community, state.model_dump_json()),
        )
        # 批量 SQL 不经过 ORM 的 flush，在整批提交后才提示检索线程。
        log_after_commit(db, notify_sources)
        return state


def lookup(db: Session, sid: int, eid: str) -> EventHit:
    """按已登记的场次和稳定事件编号通过主键/唯一索引 O(log N) 定位。"""
    conn = db.connection()
    member = conn.exec_driver_sql(
        "SELECT digest, active FROM interaction_members WHERE session_id = ? AND event_id = ?",
        (sid, eid),
    ).fetchone()
    if member is None:
        raise KeyError(eid)
    digest, is_active = str(member[0]), bool(member[1])
    ev_row = conn.exec_driver_sql(
        "SELECT record_json FROM interaction_events WHERE session_id = ? AND event_id = ? AND digest = ?",
        (sid, eid, digest),
    ).fetchone()
    if ev_row is None:
        raise KeyError(eid)
    record = EventRecord.model_validate_json(ev_row[0])
    record.active = is_active and current_index(db, sid) is not None
    if record.active and record.event.kind == "speech":
        record.active = bool(
            conn.execute(
                text(
                    "WITH " + CURRENT_AUDIO + " SELECT EXISTS(SELECT 1 FROM current_audio WHERE sid=:sid AND rev=:rev)"
                ),
                {**_scope_params(sid), "rev": record.event.revision},
            ).scalar_one()
        )
    return EventHit(session_id=sid, record=record)


def copies(db: Session, eid: str) -> Iterator[EventHit]:
    """从重建或合并后的各本机快照按 event_id 索引解析同一事件。"""
    rows = (
        db.connection()
        .exec_driver_sql(
            "SELECT session_id FROM interaction_members WHERE event_id = ? ORDER BY session_id",
            (eid,),
        )
        .fetchall()
    )
    for (sid,) in rows:
        yield lookup(db, int(sid), eid)


_ACTIVE_JOIN = """ FROM interaction_members m
    JOIN interaction_events e
      ON e.session_id = m.session_id AND e.event_id = m.event_id AND e.digest = m.digest
   WHERE m.session_id = :sid AND m.active = 1
     AND (e.kind != 'speech' OR EXISTS (
          SELECT 1 FROM current_audio a WHERE a.sid = :sid AND a.rev = e.revision)) """


def timeline_markers(
    db: Session, sid: int, lag: float, *, chat_only: bool = False
) -> Iterator[tuple[float, str]] | None:
    """读取当前场次已发布的非语音标记，仅在只有接收时间时扣除弹幕延迟。"""
    if current_index(db, sid) is None:
        return None
    rows = db.connection().execute(
        text("""
        SELECT e.stamp, coalesce(nullif(e.body_text, ''),e.kind),
               CASE WHEN :lag=0 THEN 0
                    WHEN json_extract(e.record_json,'$.event.media_offset_at') IS NULL
                     AND json_extract(e.record_json,'$.event.occurred') IS NULL THEN :lag ELSE 0 END
          FROM interaction_members m JOIN interaction_events e
            ON e.session_id=m.session_id AND e.event_id=m.event_id AND e.digest=m.digest
         WHERE m.session_id=:sid AND m.active=1 AND e.kind!='speech' AND e.stamp!=''
           AND (:chat_only=0 OR e.kind='chat')
    """),
        {"sid": sid, "lag": lag, "chat_only": int(chat_only)},
    )
    return ((datetime_epoch(datetime.fromisoformat(stamp)) - delay, body) for stamp, body, delay in rows)


def active_records(db: Session, sid: int, kind: EventKind | None = None) -> Iterator[EventRecord]:
    """只读取最近一次完整发布的快照。"""
    if current_index(db, sid) is None:
        return
    query = "WITH " + CURRENT_AUDIO + " SELECT e.record_json" + _ACTIVE_JOIN + "AND (:kind IS NULL OR e.kind = :kind)"
    for (value,) in db.connection().execute(text(query), {**_scope_params(sid), "kind": kind}):
        yield EventRecord.model_validate_json(value)


class InvalidEventQuery(ValueError):
    """互动检索词不能安全传入全文索引。"""


def list_events(db: Session, sid: int, q: str, kind: EventKind | None, offset: int, limit: int) -> EventPage:
    """从关系表与 FTS5 索引分页，普通页面查询无须扫描弹幕文件或解包 JSON 成员列表。"""
    from app.analysis.transcription.vocabulary import search_terms

    cleaned_q = q.strip()
    if "\x00" in cleaned_q:
        raise InvalidEventQuery("检索词不能包含空字符")
    conn = db.connection()
    if not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN")
    if db.get(RecordingSession, sid) is None:
        raise KeyError(sid)
    state = current_index(db, sid)
    if state is None:
        return EventPage(index=None, total=0, items=[])

    terms_list = search_terms(db, sid, cleaned_q) if cleaned_q else []
    fts_words = sorted({w for w in terms_list if len(w) >= 3})
    fts_clause = ""
    extra_params: dict[str, object] = {}
    if fts_words:
        extra_params["fts_match"] = " OR ".join('"' + w.replace('"', '""') + '"' for w in fts_words)
        fts_clause = (
            " AND (length(t.value) < 3 OR CAST(e.id AS TEXT) IN ("
            "SELECT source_key FROM fts_search_index(:fts_match) WHERE doc_type='interaction_event'))"
        )

    where = (
        _ACTIVE_JOIN
        + f"""AND (:kind IS NULL OR e.kind = :kind)
        AND (:q = '' OR e.uid = :q OR EXISTS (
             SELECT 1 FROM json_each(:terms) t
              WHERE (instr(blc_casefold(e.body_text), blc_casefold(t.value)) > 0
                 OR instr(blc_casefold(e.actor), blc_casefold(t.value)) > 0){fts_clause}))"""
    )
    params = {
        **_scope_params(sid),
        **extra_params,
        "kind": kind,
        "q": cleaned_q,
        "terms": json.dumps(terms_list, ensure_ascii=False),
        "offset": offset,
        "limit": limit,
    }
    conn = search_connection(db)
    total = conn.execute(text("WITH " + CURRENT_AUDIO + " SELECT count(*)" + where), params).scalar_one()
    rows = conn.execute(
        text(
            "WITH "
            + CURRENT_AUDIO
            + " SELECT e.record_json"
            + where
            + """ ORDER BY
        julianday(NULLIF(e.stamp, '')),
        e.record_ord,
        e.offset_ord,
        e.event_id,
        e.digest
        LIMIT :limit OFFSET :offset"""
        ),
        params,
    )
    return EventPage(
        index=state,
        total=total,
        items=[EventHit(session_id=sid, record=EventRecord.model_validate_json(row[0])) for row in rows],
    )


def edge_id(relation: str, source: str, target: str) -> str:
    """相同关系只占一条有方向的边，两笔 SC 仍可共享同一个回应。"""
    return stable_id(relation, source, target)
