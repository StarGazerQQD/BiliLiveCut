# ruff: noqa: D100
from __future__ import annotations

import json
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import text
from sqlmodel import Session

from app.analysis import vector_search
from app.analysis.hybrid import SearchUnavailable, rank
from app.analysis.knowledge import REVISION, Category, Decision, Scope, Version, scope_for
from app.db.schema import rebuild_knowledge_index
from app.db.search_epochs import invalidate_lexical, lexical_revision
from app.db.session import search_connection


def validate_query(query: str) -> None:
    """在筛选知识库或调用全文索引前拒绝空字符。"""
    if "\x00" in query:
        raise ValueError("检索词不能包含空字符")


class SearchPage(BaseModel):
    """返回匹配总数，分页不会改变筛选和排序。"""

    items: list[Version]
    total: int


class VocabularyUse(BaseModel):
    """已经保存的派生记录及其实际提示或文本替换状态。"""

    kind: str
    reference: str
    status: str


def vocabulary_uses(db: Session, entry: str, sequence: int, *, offset: int, limit: int) -> list[VocabularyUse]:
    """按精确修订查找原文、窗口、使用过这些原文的摘要及云端请求。"""
    from app.analysis.source_history import REVISION_PREFIX, SUMMARY_PREFIX
    from app.analysis.transcription.vocabulary import WINDOW_USE
    from app.clipping.approved_sources import APPROVAL_PREFIX

    rows = db.connection().execute(
        text("""
        WITH receipts(kind, ref, receipt) AS (
            SELECT CASE json_extract(value,'$.kind') WHEN 'manual' THEN 'corrected_transcript' ELSE 'transcript' END,
                   json_extract(value,'$.id'), json_extract(value,'$.vocabulary')
              FROM app_settings WHERE key GLOB :transcripts AND json_extract(value,'$.kind') != 'withdrawn'
            UNION ALL
            SELECT 'window', key, json_extract(value,'$.receipt.asr_vocabulary')
              FROM app_settings WHERE key GLOB :windows
            UNION ALL
            SELECT 'window', json_extract(i.value,'$.id'),
                   json_extract(i.value,'$.detail.prompt_evidence.asr_vocabulary')
              FROM hotspot_events h,
                   json_each(CASE WHEN json_valid(h.evidence_json) THEN h.evidence_json END,'$.items') i
              WHERE json_extract(i.value,'$.detail.prompt_evidence.asr_vocabulary') IS NOT NULL
                AND json_extract(i.value,'$.detail.vocabulary_ref') IS NULL
        ), matches AS (
            SELECT r.kind, r.ref,
              CASE WHEN EXISTS (SELECT 1 FROM json_each(r.receipt,'$.applied_aliases') a
                         WHERE a.value = json_extract(v.value,'$.alias_key'))
                   THEN 'applied' ELSE t.value END status
              FROM receipts r, json_each(r.receipt,'$.revisions') v, json_each(r.receipt,'$.terms') t
              WHERE json_extract(v.value,'$.entry')=:entry AND json_extract(v.value,'$.sequence')=:seq
                AND t.key=json_extract(v.value,'$.term')
        ), source_revisions AS (
            SELECT ref FROM matches WHERE kind IN ('transcript','corrected_transcript')
                AND status IN ('supplied','applied','split')
        )
        SELECT DISTINCT kind, ref,
               CASE WHEN kind='corrected_transcript' THEN 'inherited_' || status ELSE status END FROM matches
        UNION
        SELECT 'summary', json_extract(s.value,'$.operation') || '/' || json_extract(s.value,'$.stage'),
               'source_revision'
          FROM app_settings s, json_each(s.value,'$.sources') src
          WHERE s.key GLOB :summaries AND json_extract(src.value,'$.revision') IN
              (SELECT ref FROM source_revisions)
        UNION
        SELECT 'approval',cast(e.id as text),'source_revision' FROM highlight_events e
              JOIN highlight_candidates c ON c.id=e.candidate_id
              JOIN app_settings s ON s.key=(:approvals || c.id || ':' || c.dedup_hash),
                   json_each(s.value,'$.snapshots') a, json_each(a.value,'$.revisions') rev
          WHERE rev.value IN (SELECT ref FROM source_revisions)
        UNION
        SELECT 'model_request',json_extract(m.value,'$.operation_id') || '/' || json_extract(m.value,'$.number'),
               coalesce(json_extract(m.value,'$.cloud_evidence.delivery'),'unconfirmed')
          FROM app_settings m,json_each(m.value,'$.cloud_evidence.knowledge') k
          WHERE m.key GLOB 'model_request:v1:*' AND json_extract(k.value,'$.entry')=:entry
            AND json_extract(k.value,'$.sequence')=:seq
        ORDER BY 1,2,3 LIMIT :limit OFFSET :offset
    """),
        {
            "transcripts": REVISION_PREFIX + "*",
            "summaries": SUMMARY_PREFIX + "*",
            "entry": entry,
            "windows": WINDOW_USE + "*",
            "approvals": APPROVAL_PREFIX,
            "seq": sequence,
            "offset": offset,
            "limit": limit,
        },
    )
    return [VocabularyUse(kind=kind, reference=ref, status=status) for kind, ref, status in rows]


def rebuild_index(db: Session) -> int:
    """从主库的全部修订重新生成共享全文索引。"""
    db.flush()
    count = rebuild_knowledge_index(db.connection())
    invalidate_lexical(db)
    return count


def lexical_statement(query: str, filters: str, args: dict[str, object]) -> str:
    """生成混合检索词面排名，评测也按同一条 SQL 核对融合结果。"""
    sql = (
        """SELECT s.key FROM main.fts_search_index f
                         JOIN main.app_settings s ON s.key=f.source_key"""
        + filters
    )
    if len(query) >= 3:
        args["phrase"] = '"' + query.replace('"', '""') + '"'
        return sql + " AND f.doc_type='knowledge' AND f.body MATCH :phrase ORDER BY f.rank,s.key"
    args["q"] = query
    return (
        sql
        + """ AND f.doc_type='knowledge'
                               AND instr(blc_casefold(f.body), blc_casefold(:q)) ORDER BY s.key"""
    )


def search(
    db: Session,
    actor: str,
    *,
    query: str = "",
    scope: Scope | None = None,
    category: Category | None = None,
    decision: Decision | None = None,
    current_only: bool = False,
    effective_at: datetime | None = None,
    known_at: datetime | None = None,
    mentioned_in: str | None = None,
    vocabulary_only: bool = False,
    hybrid: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> SearchPage:
    """选择每项的最新修订，再按可见范围、有效时点及原样输入的检索词筛选。"""
    validate_query(query)
    token = vector_search.snapshot(db) if hybrid and query.strip() and decision != "withdrawn" else None
    conditions = [
        "s.key GLOB :prefix",
        """NOT EXISTS (SELECT 1 FROM main.app_settings next
             WHERE next.key > s.key AND next.key < substr(s.key,1,length(s.key)-16) || '~')""",
        "(json_extract(s.value,'$.scope.kind') != 'user' OR json_extract(s.value,'$.scope.key') = :actor)",
    ]
    args: dict[str, object] = {
        "prefix": REVISION + "*",
        "actor": scope_for(db, "user", None, actor).key,
        "limit": limit,
        "offset": offset,
    }
    if scope is not None:
        conditions.extend(
            ["json_extract(s.value,'$.scope.kind') = :kind", "json_extract(s.value,'$.scope.key') = :key"]
        )
        args.update(kind=scope.kind, key=scope.key)
    if category is not None:
        conditions.append("json_extract(s.value,'$.statement.category') = :category")
        args["category"] = category
    if vocabulary_only:
        conditions.append("json_type(s.value,'$.statement.vocabulary') = 'object'")
    if decision is not None:
        conditions.append("json_extract(s.value,'$.decision') = :decision")
        args["decision"] = decision
    if current_only:
        conditions.append("json_extract(s.value,'$.decision') != 'withdrawn'")
    if effective_at is not None:
        conditions.extend(
            [
                "(json_extract(s.value,'$.statement.effective_from') IS NULL OR "
                "julianday(json_extract(s.value,'$.statement.effective_from')) <= julianday(:at))",
                "(json_extract(s.value,'$.statement.effective_until') IS NULL OR "
                "julianday(json_extract(s.value,'$.statement.effective_until')) > julianday(:at))",
            ]
        )
        args["at"] = effective_at.isoformat()
    if known_at is not None:
        conditions.append("julianday(json_extract(s.value,'$.recorded_at')) <= julianday(:known)")
        args["known"] = known_at.isoformat()
    if mentioned_in is not None:
        conditions.append("instr(blc_casefold(:material), blc_casefold(json_extract(s.value,'$.statement.topic'))) > 0")
        args["material"] = mentioned_in
    query = query.strip()
    if hybrid and query and decision != "withdrawn":
        conditions.append("json_extract(s.value,'$.decision') != 'withdrawn'")
        filters = " WHERE " + " AND ".join(conditions)
        visible = " FROM main.app_settings s" + filters
        conn = search_connection(db)
        lexical_sql = lexical_statement(query, filters, args)

        def literal() -> list[str]:
            return list(conn.execute(text(lexical_sql), args).scalars())

        if token is not None:
            window = vector_search.indexed(
                token,
                query,
                lambda: conn.execute(text("SELECT s.key" + visible + " ORDER BY s.key"), args).scalars(),
                literal,
                filters=lexical_sql,
                lexical_version=lexical_revision(db),
                args=args,
                offset=offset,
                limit=limit,
            )
            hits, total = window
        else:
            documents = conn.execute(
                text(
                    "SELECT s.key,"
                    "coalesce(json_extract(s.value,'$.statement.topic'),json_extract(s.value,'$.title'),''),"
                    "coalesce(json_extract(s.value,'$.statement.body'),json_extract(s.value,'$.body'),'')"
                    + visible
                    + " ORDER BY s.key"
                ),
                args,
            )
            keys = rank(query, ((key, topic + " " + body) for key, topic, body in documents), literal())
            hits, total = keys[offset : offset + limit], len(keys)
        args["hits"] = json.dumps(hits)
        rows = conn.execute(
            text(
                "SELECT s.value FROM json_each(:hits) h CROSS JOIN main.app_settings s ON s.key=h.value"
                + filters
                + " ORDER BY h.key"
            ),
            args,
        )
        page = SearchPage(items=[Version.model_validate_json(r[0]) for r in rows], total=total)
        vector_search.verify(token)
        if len(page.items) != len(hits):
            raise SearchUnavailable("知识来源发生变化，请重新检索")
        return page
    if query:
        if len(query) >= 3:
            conditions.append(
                "s.key IN (SELECT source_key FROM main.fts_search_index "
                "WHERE doc_type='knowledge' AND body MATCH :phrase)"
            )
            args["phrase"] = '"' + query.replace('"', '""') + '"'
        else:
            conditions.append(
                "s.key IN (SELECT source_key FROM main.fts_search_index "
                "WHERE doc_type='knowledge' AND instr(blc_casefold(body),blc_casefold(:q)))"
            )
            args["q"] = query
    where = " FROM main.app_settings s WHERE " + " AND ".join(conditions)
    conn = search_connection(db)
    total = conn.execute(text("SELECT count(*)" + where), args).scalar_one()
    rows = conn.execute(
        text(
            "SELECT s.value"
            + where
            + " ORDER BY json_extract(s.value,'$.recorded_at') DESC,s.key LIMIT :limit OFFSET :offset"
        ),
        args,
    )
    return SearchPage(items=[Version.model_validate_json(row[0]) for row in rows], total=total)


def related(db: Session, item: Version) -> tuple[list[Version], Version | None]:
    """同一作用域内保留相互矛盾的解释，并独立查找本库最早收录的出现证据。"""
    rows = db.connection().exec_driver_sql(
        """SELECT value FROM app_settings s WHERE key GLOB ?
           AND json_extract(value,'$.scope.kind')=? AND json_extract(value,'$.scope.key')=?
           AND json_extract(value,'$.statement.topic')=? AND json_extract(value,'$.decision')!='withdrawn'
           AND NOT EXISTS (SELECT 1 FROM app_settings n
             WHERE n.key>s.key AND n.key<substr(s.key,1,length(s.key)-16)||'~')
           ORDER BY s.key""",
        (REVISION + "*", item.scope.kind, item.scope.key, item.statement.topic),
    )
    same_topic = [Version.model_validate_json(row[0]) for row in rows]
    conflicts = [
        v
        for v in same_topic
        if v.entry != item.entry
        and v.statement.form == item.statement.form
        and v.statement.form in {"definition", "statement"}
        and v.statement.category == item.statement.category
        and v.statement.body != item.statement.body
    ]
    first = (
        db.connection()
        .exec_driver_sql(
            """SELECT first.value FROM app_settings first
           WHERE first.key GLOB ? AND json_extract(first.value,'$.statement.form')='occurrence'
           AND json_extract(first.value,'$.scope.kind')=? AND json_extract(first.value,'$.scope.key')=?
           AND json_extract(first.value,'$.statement.topic')=?
           AND EXISTS (SELECT 1 FROM app_settings current
             WHERE current.key >= first.key AND current.key < substr(first.key,1,length(first.key)-16)||'~'
             AND json_extract(current.value,'$.statement.topic')=json_extract(first.value,'$.statement.topic')
             AND json_extract(current.value,'$.decision')!='withdrawn'
             AND NOT EXISTS (SELECT 1 FROM app_settings n
               WHERE n.key>current.key AND n.key<substr(current.key,1,length(current.key)-16)||'~'))
           ORDER BY json_extract(first.value,'$.recorded_at'), first.key LIMIT 1""",
            (REVISION + "*", item.scope.kind, item.scope.key, item.statement.topic),
        )
        .scalar_one_or_none()
    )
    return conflicts, Version.model_validate_json(first) if first else None
