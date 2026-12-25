"""网感资料库测试:关联度评分、入库去重、聚合、清理与采集解析。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.analysis import llm as llm_mod
from app.db.entities import TrendItem, utcnow
from app.db.session import get_session
from app.trends import collector as collector_mod
from app.trends import store
from app.trends.collector import TrendRecord, collect_trends

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


@pytest.mark.parametrize(
    "url",
    [
        None,
        12,
        "file:///local",
        "javascript:void(0)",
        "//host",
        "https://a:99999/",
        "https://user@example.invalid",
        "https://bad\nhost",
        "https://a\\b",
    ],
)
def test_invalid_trend_urls_leave_readable_content(url: object) -> None:
    record = collector_mod._coerce_record({"title": "话题", "summary": "摘要", "url": url})
    assert record is not None and record.url is None and record.summary == "摘要"


def test_trend_url_rules_cover_storage_and_legacy_search_sources(temp_db: None) -> None:
    from app.web.services.trends import trends_overview

    invalid = "file:///invalid"
    valid = "https://example.invalid/path?q=left%20right"
    item = TrendRecord(source="web", title="测试", url=invalid)
    assert store.save_trends([item]) == 1
    with get_session() as db:
        row = db.exec(select(TrendItem)).one()
        assert row.url is None and json.loads(row.raw_json or "{}")["url"] is None
        row.url = invalid
        row.raw_json = json.dumps(
            {
                "search": {
                    "collected_at": utcnow().isoformat(),
                    "sources": [
                        {"source_id": str(i), "title": "来源", "site_name": None, "published_at": None, "url": url}
                        for i, url in enumerate([invalid, valid])
                    ],
                }
            }
        )
        db.add(row)
    overview = trends_overview()["items"][0]
    assert overview["url"] is None
    assert [source["url"] for source in overview["search"]["sources"]] == [valid]
    item.url = valid
    store.save_trends([item])
    item.url = invalid
    store.save_trends([item])
    assert trends_overview()["items"][0]["url"] == valid


def test_relevance_score_pure() -> None:
    """命中带权热词应给出正分,无命中为 0,强命中接近满分。"""
    weights = [("吃鸡", 1.0), ("名场面", 0.8), ("无关词", 0.5)]
    score, matched = store.relevance_score("今天这波吃鸡真是名场面", weights)
    assert score > 0.5
    assert "吃鸡" in matched and "名场面" in matched
    assert store.relevance_score("毫不相关的内容", weights) == (0.0, [])
    assert store.relevance_score("", weights) == (0.0, [])


def test_mixed_case_terms_count_once_at_maximum_heat() -> None:
    weights = [(" DeepSeek ", 1.0), ("AI", 0.5), ("deepseek", 0.125), ("AI", 0.25)]
    for terms in (weights, weights[::-1]):
        assert store.relevance_score("ai DeepSeek DEEPSEEK", terms) == (0.75, ["DeepSeek", "AI"])


def test_distinct_hits_preserve_suffix_order_and_casefold() -> None:
    weights = [("bc", 0.5), ("abc", 0.5), ("Straße", 0.5)]
    assert store.relevance_score("abc" * 200 + " STRASSE", weights) == (0.75, ["abc", "bc", "Straße"])


def test_segment_trends_are_lazy_and_refreshed_between_segments(temp_db: None) -> None:
    segment = store.SegmentTrends(7)
    assert segment.score("") == (0.0, [])
    store.save_trends([TrendRecord(source="b", title="t1", tags=["吃鸡"], heat=90)])
    assert segment.score("吃鸡") == (0.45, ["吃鸡"])
    store.save_trends([TrendRecord(source="b", title="t2", tags=["新话题"], heat=80)])
    assert segment.score("新话题") == (0.0, [])
    assert store.SegmentTrends(7).score("新话题") == (0.4, ["新话题"])
    assert len(store.recent_trends(limit=-1)) == 1
    assert not store.recent_trends(limit=0)


def test_relevance_score_ignores_short_terms() -> None:
    """长度小于 2 的热词应被忽略,避免噪声误命中。"""
    score, matched = store.relevance_score("abc", [("a", 1.0)])
    assert score == 0.0
    assert matched == []


def test_save_and_recent_and_dedupe(temp_db: None) -> None:
    """入库后可查询;同 source+title 再次入库应去重并累加 seen_count。

    :param temp_db: 隔离数据库夹具。
    """
    recs = [
        TrendRecord(
            source="bilibili",
            title="A话题",
            category="游戏",
            tags=["吃鸡", "名场面"],
            heat=80,
        ),
        TrendRecord(source="douyin", title="B话题", category="搞笑", tags=["整活"], heat=50),
    ]
    assert store.save_trends(recs) == 2
    items = store.recent_trends(limit=10, days=7)
    assert len(items) == 2
    assert items[0].title == "A话题"  # 按热度降序

    # 再次入库 A话题(更高热度、新增标签)。
    store.save_trends(
        [
            TrendRecord(source="bilibili", title="A话题", tags=["逆风翻盘"], heat=95),
        ]
    )
    items = store.recent_trends(limit=10, days=7)
    assert len(items) == 2  # 未新增条目
    a = next(it for it in items if it.title == "A话题")
    assert a.seen_count == 2
    assert a.heat == 95
    assert a.heat_peak == 95
    assert "逆风翻盘" in json.loads(a.tags_json)


def test_trend_hash_is_unique_even_for_direct_inserts(temp_db: None) -> None:
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed: trend_items.content_hash"), get_session() as db:
        db.add_all([TrendItem(title="同题", content_hash="same") for _ in range(2)])
        db.flush()


def test_parallel_and_same_batch_trends_keep_every_observation(temp_db: None) -> None:
    ready = Barrier(4, timeout=15)

    def collect(index: int) -> int:
        record = TrendRecord(source="web", title="同题", tags=[str(index)], heat=10 + index)
        ready.wait()
        return store.save_trends([record, record])

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(collect, range(4))) == [2] * 4
    (item,) = store.recent_trends()
    assert (item.seen_count, item.heat_peak) == (8, 13)
    assert sorted(json.loads(item.tags_json)) == ["0", "1", "2", "3"]


def test_heat_keeps_repeated_tags_and_first_seen_ties(temp_db: None) -> None:
    with get_session() as db:
        db.add_all(
            [
                TrendItem(title="甲", content_hash="a", heat=1.25, keywords_json=json.dumps(["乙", "甲", "乙", "甲"])),
                TrendItem(
                    title="乙",
                    content_hash="b",
                    heat=99,
                    keywords_json=json.dumps(["旧"]),
                    collected_at=utcnow() - timedelta(days=8),
                ),
            ]
        )
    assert store.keyword_heat() == [{"keyword": k, "heat": 2.5, "count": 2} for k in ("乙", "甲")]
    assert store.keyword_heat(top=0) == []
    with get_session() as db:
        db.add(TrendItem(title="坏", content_hash="c", heat=1, keywords_json="["))
    with pytest.raises(json.JSONDecodeError):
        store.keyword_heat()


def test_keyword_heat_aggregation(temp_db: None) -> None:
    """热词聚合应按热度汇总并降序返回。

    :param temp_db: 隔离数据库夹具。
    """
    store.save_trends(
        [
            TrendRecord(source="b", title="t1", tags=["吃鸡"], category="游戏", heat=60),
            TrendRecord(source="b", title="t2", tags=["吃鸡"], category="游戏", heat=40),
            TrendRecord(source="b", title="t3", tags=["整活"], heat=30),
        ]
    )
    kws = store.keyword_heat(days=7, top=10)
    top = {k["keyword"]: k for k in kws}
    assert top["吃鸡"]["count"] == 2
    assert top["吃鸡"]["heat"] == 100.0
    assert kws[0]["keyword"] == "吃鸡"  # 热度最高排第一


def test_match_text_db(temp_db: None) -> None:
    """文本与近期热门标签的关联度应可从库中计算。

    :param temp_db: 隔离数据库夹具。
    """
    store.save_trends(
        [
            TrendRecord(source="b", title="t1", tags=["吃鸡", "名场面"], heat=90),
        ]
    )
    score, matched = store.match_text("这把吃鸡操作太秀了", days=7)
    assert score > 0
    assert "吃鸡" in matched
    assert store.match_text("完全无关的文字", days=7) == (0.0, [])


def test_purge_old(temp_db: None) -> None:
    """超过保留期的条目应被清理。

    :param temp_db: 隔离数据库夹具。
    """
    store.save_trends([TrendRecord(source="b", title="old", tags=["x"], heat=10)])
    with get_session() as db:
        item = db.exec(__import__("sqlmodel").select(TrendItem)).first()
        item.collected_at = utcnow() - timedelta(days=30)
        db.add(item)
    assert store.purge_old(days=14) == 1
    assert store.recent_trends(limit=10) == []


def test_collect_trends_disabled(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """未启用时采集应直接返回空列表,不调用模型。

    :param temp_db: 隔离数据库夹具。
    :param monkeypatch: pytest 夹具。
    """
    monkeypatch.setattr(collector_mod.settings, "trend_enabled", False, raising=False)
    assert collect_trends() == []


def test_failed_trend_response_is_distinct_from_empty_results(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    import pytest

    monkeypatch.setattr(collector_mod.settings, "trend_enabled", True)
    monkeypatch.setattr(collector_mod.settings, "trend_web_search", True)
    for response in (
        None,
        "invalid response body",
        '[{"title":null}]',
        '{"error":"failed","details":[]}',
        '{"title":null,"tags":[]}',
    ):
        monkeypatch.setattr(llm_mod, "call_trend_search", lambda *args, body=response, **kwargs: body)
        with pytest.raises(RuntimeError, match="网感采集"):
            collect_trends()
    monkeypatch.setattr(llm_mod, "call_trend_search", lambda *args, **kwargs: "[]")
    assert collect_trends() == []


def test_collect_trends_parses_mocked_llm(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """启用并 mock 联网搜索返回 JSON 数组时,应解析为记录。

    :param temp_db: 隔离数据库夹具。
    :param monkeypatch: pytest 夹具。
    """
    monkeypatch.setattr(collector_mod.settings, "trend_enabled", True, raising=False)
    monkeypatch.setattr(collector_mod.settings, "trend_web_search", True, raising=False)
    payload = json.dumps(
        [
            {
                "source": "bilibili",
                "category": "游戏",
                "title": "热门话题X",
                "summary": "很火",
                "tags": ["吃鸡", "名场面"],
                "heat": 88,
                "url": "",
            },
            {"title": ""},  # 无标题,应被丢弃
            "非对象",  # 非 dict,应被丢弃
        ]
    )
    monkeypatch.setattr(llm_mod, "call_web_search", lambda *a, **k: payload)

    recs = collect_trends()
    assert len(recs) == 1
    assert recs[0].title == "热门话题X"
    assert recs[0].heat == 88.0
    assert "吃鸡" in recs[0].tags

    # 入库验证。
    assert store.save_trends(recs) == 1


def test_collect_trends_caps_request_and_salvages_truncated_array(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    """单次采集最多请求 12 条，且应保留截断前的完整对象。"""
    monkeypatch.setattr(collector_mod.settings, "trend_enabled", True, raising=False)
    monkeypatch.setattr(collector_mod.settings, "trend_web_search", True, raising=False)
    monkeypatch.setattr(collector_mod.settings, "trend_max_items", 40, raising=False)
    prompts: list[str] = []

    def fake_search(prompt: str, *_args, **_kwargs) -> str:
        prompts.append(prompt)
        return '[{"title":"完整一","source":"web"},{"title":"完整二"},{"title":"截断"'

    monkeypatch.setattr(llm_mod, "call_trend_search", fake_search)

    records = collect_trends()

    assert [record.title for record in records] == ["完整一", "完整二"]
    assert prompts and "最多 12 条" in prompts[0]
