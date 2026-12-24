from __future__ import annotations

import json
from collections.abc import Iterable, Sequence

from sqlalchemy.engine import Connection
from sqlmodel import Session, select

from app.db.entities import TrendItem
from app.trends._urls import trend_url


def _merge_terms(items: Iterable[tuple[int | None, str]], field: str) -> str:
    terms: dict[str, None] = {}
    for item_id, encoded in items:
        error = f"网感记录 {item_id} 的 {field} 不是有效的字符串列表，已停止合并"
        try:
            values = json.loads(encoded)
        except (ValueError, TypeError) as exc:
            raise RuntimeError(error) from exc
        if not isinstance(values, list) or not all(isinstance(term, str) for term in values):
            raise RuntimeError(error)
        terms.update(dict.fromkeys(values))
    return json.dumps(list(terms), ensure_ascii=False)


def _latest(values: Iterable[str | None]) -> str | None:
    return next((value for value in values if value and value.strip()), None)


def merge_duplicate_trends(conn: Connection, hashes: Sequence[str]) -> None:
    """仅合并已备份的重复组，提交和回滚由外层升级事务负责。"""
    with Session(bind=conn, join_transaction_mode="rollback_only") as db:
        for key in hashes:
            rows = db.exec(select(TrendItem).where(TrendItem.content_hash == key).order_by(TrendItem.id)).all()
            if len(rows) < 2 or not key:
                raise RuntimeError("网感记录指纹异常，已停止合并")
            keeper = rows[0]
            # 相同采集时间以编号较大的记录为准，保留最小编号供旧引用使用。
            ordered = sorted(rows, key=lambda row: row.collected_at)
            latest = ordered[-1]
            count = sum(row.seen_count for row in rows)
            if not 0 <= count <= 2**63 - 1:
                raise RuntimeError(f"网感记录 {keeper.id} 的累计次数超出范围，已停止合并")
            keeper.tags_json = _merge_terms(((row.id, row.tags_json) for row in ordered), "tags_json")
            keeper.keywords_json = _merge_terms(((row.id, row.keywords_json) for row in ordered), "keywords_json")
            keeper.first_seen_at = min(row.first_seen_at for row in rows)
            keeper.collected_at = latest.collected_at
            keeper.heat_peak = max(max(row.heat_peak, row.heat) for row in rows)
            keeper.heat = latest.heat
            keeper.seen_count = count
            keeper.source = latest.source
            keeper.title = latest.title
            keeper.summary = _latest(row.summary for row in reversed(ordered))
            keeper.category = _latest(row.category for row in reversed(ordered))
            keeper.url = _latest(trend_url(row.url) for row in reversed(ordered))
            keeper.raw_json = _latest(row.raw_json for row in reversed(ordered))
            for item in rows[1:]:
                db.delete(item)
            db.flush()
