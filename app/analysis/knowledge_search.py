# ruff: noqa: D100
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import text
from sqlmodel import Session

from app.analysis.knowledge import REVISION, Category, Decision, Scope, Version, scope_for


class SearchPage(BaseModel):
    """返回匹配总数，分页不会改变筛选和排序。"""

    items: list[Version]
    total: int


def _index(db: Session, *, rebuild: bool = False) -> None:
    conn = db.connection()
    if rebuild:
        conn.exec_driver_sql("DROP TABLE IF EXISTS temp.knowledge_fts")
    conn.exec_driver_sql(
        "CREATE VIRTUAL TABLE IF NOT EXISTS temp.knowledge_fts USING fts5(topic,body,tokenize='trigram')"
    )
    # 权威修订只追加，索引与当前连接共存；事务回滚时增量也随之撤回。
    conn.exec_driver_sql(
        """INSERT INTO temp.knowledge_fts(rowid,topic,body)
           SELECT rowid, json_extract(value,'$.statement.topic'), json_extract(value,'$.statement.body')
           FROM main.app_settings
           WHERE rowid > coalesce((SELECT max(rowid) FROM temp.knowledge_fts),0) AND key GLOB ?""",
        (REVISION + "*",),
    )


def rebuild_index(db: Session) -> int:
    """丢弃当前连接的派生索引，从主库修订重新生成。"""
    _index(db, rebuild=True)
    return db.connection().exec_driver_sql("SELECT count(*) FROM temp.knowledge_fts").scalar_one()


def search(
    db: Session,
    actor: str,
    *,
    query: str = "",
    scope: Scope | None = None,
    category: Category | None = None,
    decision: Decision | None = None,
    effective_at: datetime | None = None,
    known_at: datetime | None = None,
    mentioned_in: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> SearchPage:
    """选择每项的最新修订，再按可见范围、有效时点及原样输入的检索词筛选。"""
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
    if decision is not None:
        conditions.append("json_extract(s.value,'$.decision') = :decision")
        args["decision"] = decision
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
        conditions.append("instr(lower(:material), lower(json_extract(s.value,'$.statement.topic'))) > 0")
        args["material"] = mentioned_in
    query = query.strip()
    if query:
        _index(db)
        if len(query) >= 3 and "\x00" not in query:
            conditions.append("s.rowid IN (SELECT rowid FROM temp.knowledge_fts WHERE knowledge_fts MATCH :phrase)")
            args["phrase"] = '"' + query.replace('"', '""') + '"'
        else:
            conditions.append(
                "s.rowid IN (SELECT rowid FROM temp.knowledge_fts "
                "WHERE instr(lower(topic),lower(:q)) OR instr(lower(body),lower(:q)))"
            )
            args["q"] = query
    where = " FROM main.app_settings s WHERE " + " AND ".join(conditions)
    conn = db.connection()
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
