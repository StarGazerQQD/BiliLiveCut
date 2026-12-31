from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Connection, ExecutionContext
from sqlmodel import select

from app.analysis.hotspot_detector import build_segment_signal_buckets
from app.analysis.source_policy import load_danmaku_coverage, session_has_danmaku
from app.analysis.topic_cluster import cluster_candidates
from app.db import job_store
from app.db.entities import (
    AppSetting,
    Danmaku,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RawSegment,
    RecordingSession,
    SegmentTask,
    TaskStatus,
    Topic,
    Transcript,
)
from app.db.session import get_session
from app.jobs.contracts import JobData, decode_job
from app.pipeline import scheduler
from app.pipeline.claiming import pop_and_claim
from app.plugins.live_source import DanmakuStatus
from app.recording.danmaku import CaptureInterval, DanmakuEvidence
from app.web.services.dashboard import danmaku_overview


@contextmanager
def _queries() -> Iterator[list[str]]:
    from app.db.session import engine

    statements: list[str] = []

    def observe(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", observe)


def test_large_history_and_timeline_have_bounded_queries(temp_db: None) -> None:
    from app.web.services.timeline import get_session_timeline, list_session_timelines
    from app.web.services.transcripts import list_recording_session_history

    now = datetime.now(UTC)
    with get_session() as db:
        for sid in range(1, 261):
            db.add(LiveRoom(id=sid, input_url=str(sid), room_id=sid, platform="local" if sid == 260 else "bilibili"))
            db.add(RecordingSession(id=sid, room_id=sid, started_at=now))
            db.add(RawSegment(id=sid, session_id=sid, seq=0, file_path=f"{sid}.ts", start_ts=now))
            db.add(Transcript(segment_id=sid, final_text="有效"))
        db.add(AppSetting(key="local_source:260", value='{"has_comments":true}'))
        for i in range(1, 261):
            db.add(RawSegment(session_id=260, seq=i, file_path=f"extra-{i}.ts", start_ts=now + timedelta(seconds=i)))
    with _queries() as history:
        rows = list_recording_session_history(kind="transcripts")
    assert [row["session_id"] for row in rows] == list(range(260, 0, -1))
    assert rows[0]["danmaku_evidence"]["available"] is True
    assert all(row["transcript_count"] == 1 for row in rows)
    assert len(history) < 40
    with _queries() as timeline:
        assert list_session_timelines(session_id=260)[0]["segment_count"] == 261
        assert get_session_timeline(260)["session"]["segment_count"] == 261
        page = list_recording_session_history(kind="transcripts", offset=58, limit=4)
    assert [row["session_id"] for row in page] == [202, 201, 200, 199]
    for sql in history + timeline:
        assert sql.count("?") <= 250, sql[:240]


@pytest.mark.parametrize("event_text", [None, "", "事件留存正文"])
def test_cluster_reads_current_transcript_only_when_event_text_is_missing(
    temp_db: None, event_text: str | None
) -> None:
    start = datetime(2026, 10, 25)
    with get_session() as db:
        db.add(
            RawSegment(
                id=1, session_id=1, seq=0, file_path="unused.mp4", start_ts=start, end_ts=start + timedelta(seconds=60)
            )
        )
        db.add(Transcript(segment_id=1, final_text="正式转写正文"))
        for index in range(2):
            candidate = HighlightCandidate(
                session_id=1,
                start_ts=start,
                peak_ts=start,
                end_ts=start + timedelta(seconds=10),
                dedup_hash=f"query-{index}",
                features_json='{"keyword_hits":["共同"]}',
            )
            db.add(candidate)
            db.flush()
            db.add(HighlightEvent(candidate_id=candidate.id, session_id=1, asr_text=event_text))
    with _queries() as queries:
        result = cluster_candidates(1)
    assert len(result) == 1 and result[0]["event_count"] == 2
    assert len([query for query in queries if "FROM transcripts" in query]) == 1
    with get_session() as db:
        topic = db.exec(select(Topic)).one()
        text = event_text or "正式转写正文"
        assert topic.summary == f"{text} {text}"


@pytest.mark.parametrize("first_text", ["首个正式正文", ""])
def test_cluster_does_not_choose_later_nonempty_or_another_session_transcript(temp_db: None, first_text: str) -> None:
    start = datetime(2026, 10, 25)
    with get_session() as db:
        for segment_id, text, session_id in [(1, "其他场次", 2), (4, "后续正文", 1), (2, first_text, 1)]:
            db.add(
                RawSegment(
                    id=segment_id,
                    session_id=session_id,
                    seq=segment_id,
                    file_path="unused.mp4",
                    start_ts=start,
                    end_ts=start + timedelta(seconds=60),
                )
            )
            db.add(Transcript(segment_id=segment_id, final_text=text))
        for index in range(2):
            candidate = HighlightCandidate(
                session_id=1,
                start_ts=start,
                peak_ts=start,
                end_ts=start + timedelta(seconds=10),
                dedup_hash=f"first-{index}",
                features_json='{"keyword_hits":["共同"]}',
            )
            db.add(candidate)
            db.flush()
            db.add(HighlightEvent(candidate_id=candidate.id, session_id=1))
    with get_session() as db:
        original_rows = db.exec(
            select(Transcript).where(
                Transcript.segment_id.in_(
                    select(RawSegment.id).where(
                        RawSegment.session_id == 1,
                        RawSegment.start_ts <= start,
                        RawSegment.end_ts >= start + timedelta(seconds=10),
                    )
                )
            )
        ).all()
        assert original_rows[0].final_text == first_text
    result = cluster_candidates(1)
    if first_text:
        assert len(result) == 1
        with get_session() as db:
            assert db.get(Topic, result[0]["id"]).summary == f"{first_text} {first_text}"
    else:
        assert result == []


def _source(evidence: DanmakuEvidence, *, local: bool = False, has_comments: bool = False) -> None:
    with get_session() as db:
        db.add(
            LiveRoom(id=1, room_id=None if local else 123, platform="local" if local else "bilibili", input_url="123")
        )
        db.add(RecordingSession(id=1, room_id=1))
        db.add(AppSetting(key="session_danmaku:1", value=evidence.model_dump_json()))
        if local:
            db.add(AppSetting(key="local_source:1", value=json.dumps({"has_comments": has_comments})))


def test_coverage_snapshot_preserves_single_interval_and_timezones(temp_db: None) -> None:
    start = datetime(2026, 10, 25, tzinfo=UTC)
    evidence = DanmakuEvidence(
        status=DanmakuStatus.FAILED,
        lag_s=2.5,
        confirmed_until=start + timedelta(seconds=55),
        intervals=[
            CaptureInterval(start=start + timedelta(seconds=30), end=start + timedelta(seconds=40)),
            CaptureInterval(start=start, end=start + timedelta(seconds=10)),
            CaptureInterval(start=start + timedelta(seconds=10), end=start + timedelta(seconds=20)),
            CaptureInterval(start=start + timedelta(seconds=50)),
            CaptureInterval(start=start + timedelta(seconds=2), end=start + timedelta(seconds=8)),
        ],
    )
    _source(evidence)
    with get_session() as db:
        snapshot = load_danmaku_coverage(db, 1)
    assert snapshot.lag_s == 2.5
    for left, right in [
        (-1, 0),
        (0, 10),
        (5, 15),
        (10, 10),
        (10, 20),
        (20, 30),
        (30, 40),
        (50, 55),
        (50, 56),
        (19, 18),
    ]:
        a, b = start + timedelta(seconds=left), start + timedelta(seconds=right)
        assert snapshot.contains(a, b) == session_has_danmaku(1, a, b)
        assert snapshot.contains(
            a.replace(tzinfo=None), b.astimezone(timezone(timedelta(hours=8)))
        ) == snapshot.contains(a, b)
    assert not snapshot.contains(start + timedelta(seconds=5), start + timedelta(seconds=15))
    assert snapshot.contains() and snapshot.contains(start)
    with get_session() as db:
        row = db.get(AppSetting, "session_danmaku:1")
        row.value = DanmakuEvidence(status=DanmakuStatus.FAILED).model_dump_json()
        db.add(row)
    assert snapshot.contains(start, start + timedelta(seconds=10))
    with get_session() as db:
        assert not load_danmaku_coverage(db, 1).contains()


@pytest.mark.parametrize("has_comments", [True, False])
def test_local_coverage_keeps_explicit_import_evidence(temp_db: None, has_comments: bool) -> None:
    start = datetime(2026, 10, 25, tzinfo=UTC)
    _source(
        DanmakuEvidence(
            status=DanmakuStatus.AVAILABLE, intervals=[CaptureInterval(start=start, end=start + timedelta(days=1))]
        ),
        local=True,
        has_comments=has_comments,
    )
    with get_session() as db:
        snapshot = load_danmaku_coverage(db, 1)
    assert snapshot.contains() is has_comments
    assert snapshot.contains(start - timedelta(days=10), start) is has_comments
    assert snapshot.contains() == session_has_danmaku(1)


@pytest.mark.parametrize("seconds", [10, 3600])
def test_bucket_builder_reads_capture_evidence_once(temp_db: None, seconds: int) -> None:
    start = datetime(2026, 10, 25, tzinfo=UTC)
    end = start + timedelta(seconds=seconds)
    _source(DanmakuEvidence(status=DanmakuStatus.AVAILABLE, intervals=[CaptureInterval(start=start, end=end)]))
    with get_session() as db:
        db.add(RawSegment(id=1, session_id=1, seq=0, file_path="unused.mp4", start_ts=start, end_ts=end))
    with _queries() as queries:
        buckets, session_id = build_segment_signal_buckets(1)
    assert session_id == 1 and len(buckets) == seconds // 10
    assert all(bucket.danmaku_count == 0 for bucket in buckets)
    assert len([query for query in queries if "FROM app_settings" in query]) == 1


@pytest.mark.parametrize("limit", [0, 1, 50, -1])
@pytest.mark.parametrize("session_id", [None, 1])
def test_danmaku_overview_preserves_order_float_sum_and_missing_sources(
    temp_db: None, limit: int, session_id: int | None
) -> None:
    start = datetime(2026, 10, 25)
    with get_session() as db:
        for index, value in enumerate([1e16, 1.0, -1e16, 0.125, 0.375] * 12):
            db.add(
                Danmaku(
                    session_id=1 + index % 2,
                    room_id=1,
                    ts=start + timedelta(seconds=index // 3),
                    content=str(index),
                    value=value,
                )
            )
    with get_session() as db:
        recent = select(Danmaku).order_by(Danmaku.ts.desc())
        values = select(Danmaku.session_id, Danmaku.value)
        if session_id is not None:
            recent = recent.where(Danmaku.session_id == session_id)
            values = values.where(Danmaku.session_id == session_id)
        expected_recent = [row.content for row in db.exec(recent).all()[:limit]]
        totals: dict[int, tuple[int, float]] = {}
        for sid, value in db.exec(values).all():
            count, intensity = totals.get(sid, (0, 0.0))
            totals[sid] = count + 1, intensity + float(value)
    with _queries() as queries:
        result = danmaku_overview(limit, session_id)
    assert [row["content"] for row in result["recent"]] == expected_recent
    assert result["total"] == sum(count for count, _ in totals.values())
    assert not result["available"]
    assert {row["session_id"]: (row["count"], row["intensity"]) for row in result["sessions"]} == {
        sid: (count, round(value, 2)) for sid, (count, value) in totals.items()
    }
    ordered = [query for query in queries if "FROM danmaku" in query and "ORDER BY danmaku.ts DESC" in query]
    assert len(ordered) == 1
    if limit >= 0:
        assert "LIMIT" in ordered[0]
    aggregates = [query for query in queries if "blc_ordered_weight_sum" in query]
    assert len(aggregates) == 1
    assert "ORDER BY danmaku.session_id, danmaku.id" in aggregates[0]


def test_danmaku_aggregate_registration_survives_connection_checkout(temp_db: None) -> None:
    from sqlalchemy import create_engine
    from sqlmodel import Session

    from app.db.session import engine
    from app.web.services.danmaku_statistics import _page_counts

    pool = create_engine(engine.url, pool_size=1, max_overflow=0)
    try:
        with Session(pool) as first:
            assert _page_counts(first, (1,)) == {}
            original = first.connection().connection.dbapi_connection
        with Session(pool) as second:
            handle = second.connection()
            assert handle.connection.dbapi_connection is original
            assert handle.info["blc_ordered_weight_sum"] is True
            with handle.exec_driver_sql("SELECT blc_ordered_weight_sum(1.0) UNION ALL SELECT 2.0") as cursor:
                assert _page_counts(second, (1,)) == {}
                assert cursor.scalars().all() == [1.0, 2.0]
    finally:
        pool.dispose()


def test_danmaku_page_counts_follow_writes_without_regrouping_floats(temp_db: None) -> None:
    from app.web.services.danmaku_statistics import _page_counts

    with get_session() as db:
        rows = [
            Danmaku(session_id=sid, room_id=1, value=weight) for weight in [1e16, 1.0, -1e16, 0.125] for sid in (2, 1)
        ]
        db.add_all(rows)
        db.flush()
        assert _page_counts(db, (1, 2, 3)) == {1: (4, 0.125), 2: (4, 0.125)}
        with db.connection().exec_driver_sql(
            "SELECT blc_ordered_weight_sum(value) FROM danmaku GROUP BY session_id"
        ) as cursor:
            assert _page_counts(db, (2, 1)) == {1: (4, 0.125), 2: (4, 0.125)}
            assert cursor.scalars().all() == [0.125, 0.125]
        with get_session() as another:
            assert _page_counts(another, (1, 2)) == {}
        rows[-1].value = 0.1
        db.delete(rows[-2])
        db.flush()
        assert _page_counts(db, (1, 2)) == {1: (4, 0.1), 2: (3, 0.0)}
        assert _page_counts(db, ()) == {}


@pytest.mark.parametrize("year", [1969, 2026])
def test_review_counts_preserve_utc_truncation_across_midnight_and_batches(temp_db: None, year: int) -> None:
    from app.analysis.timeline import datetime_epoch
    from app.web.services.danmaku_statistics import review_danmaku_counts

    start = datetime(year, 12, 31, 23, 59, 55, 250000)
    end = start + timedelta(seconds=11)
    origin = int(datetime_epoch(start))
    times = (
        [start - timedelta(microseconds=1), start]
        + [start + timedelta(microseconds=749999)] * 4097
        + [
            start + timedelta(microseconds=4749999),
            start + timedelta(microseconds=4750000),
            end,
            end + timedelta(microseconds=1),
        ]
    )
    expected = [0, 0]
    for stamp in times:
        idx = (int(datetime_epoch(stamp)) - origin) // 5
        if start <= stamp <= end and 0 <= idx < len(expected):
            expected[idx] += 1
    with get_session() as db:
        db.add_all([Danmaku(session_id=1, room_id=1, ts=t) for t in times])
        db.add(Danmaku(session_id=1, room_id=1, ts=start, msg_type="gift"))
        db.add(Danmaku(session_id=2, room_id=1, ts=start))
        db.flush()
        assert review_danmaku_counts(db, 1, start, end, origin, 2) == expected
        assert review_danmaku_counts(db, 1, start, end, origin, 3) == [*expected, 1]


def test_review_density_does_not_materialize_whole_window(temp_db: None) -> None:
    import tracemalloc

    from app.web.services.danmaku_statistics import review_danmaku_counts

    start = datetime(2026, 1, 1)
    end = start + timedelta(seconds=10)
    origin = int(start.replace(tzinfo=UTC).timestamp())
    with get_session() as db:
        db.connection().exec_driver_sql(
            """WITH RECURSIVE batches(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM batches WHERE n<256)
               INSERT INTO danmaku(session_id, room_id, ts, msg_type, value)
               SELECT 1,1,'2026-01-01 00:00:00.000001','danmaku',1 FROM batches a CROSS JOIN batches b"""
        )
        tracing = tracemalloc.is_tracing()
        if not tracing:
            tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            counts = review_danmaku_counts(db, 1, start, end, origin, 2)
            peak = tracemalloc.get_traced_memory()[1] - before
        finally:
            if not tracing:
                tracemalloc.stop()
        assert counts == [65536, 0]
        assert peak < 7 * 1024 * 1024


def _job(index: int) -> JobData:
    timestamp = (datetime(2026, 10, 25, tzinfo=UTC) + timedelta(seconds=index % 5)).isoformat()
    return JobData(
        version=1,
        id=f"job-{index}",
        type="query_test",
        label="查询回归",
        owner="alice" if index % 2 else "bob",
        payload={"value": index},
        dedup_key=None,
        cancellable_while_running=True,
        status="queued",
        progress=0,
        message="等待执行",
        result=None,
        error=None,
        attempt=1,
        created_at=timestamp,
        updated_at=timestamp,
        started_at=None,
        finished_at=None,
        recovered=False,
    )


def test_import_progress_only_loads_visible_jobs_in_batches(temp_db: None) -> None:
    from fastapi import Request

    from app.db.import_records import IMPORT_PREFIX, ImportRecord
    from app.web.routers.recording_imports import get_imports

    request = Request({"type": "http", "state": {"auth_user": "alice", "auth_role": "reviewer"}})
    with get_session() as db:
        for index in range(401):
            job = _job(index)
            key = f"{index:032x}"
            job.update(type="local_import", payload={"import_id": key}, owner="alice")
            record = ImportRecord(
                id=key,
                title="测试",
                video_name="clip.ts",
                owner="alice",
                created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
                session_id=index + 1,
                job_id=job["id"],
            )
            db.add(AppSetting(key=IMPORT_PREFIX + key, value=record.storage_json()))
            if index:
                db.add(AppSetting(key=f"web_job:{job['id']}", value=json.dumps(job)))
        db.add(AppSetting(key=IMPORT_PREFIX + "other", value='{"owner":"bob"}'))
    with get_session() as db:
        job["message"] = "已迁移"
        job_store._write(db, job)
    with _queries() as queries:
        rows = get_imports(request)["imports"]
    assert len([sql for sql in queries if sql.startswith("SELECT")]) <= 13
    assert len(rows) == 401
    assert rows[0]["job"]["message"] == "已迁移"
    assert rows[1]["job"]["id"] == "job-399"
    assert rows[-1]["job"] is None
    assert rows[-1]["analysis"]["total"] == 0


@pytest.mark.parametrize("limit", [0, 1, 12, 500, 900])
@pytest.mark.parametrize("owner", [None, "alice", "missing"])
def test_streamed_jobs_preserve_owner_stable_ties_and_limit(temp_db: None, limit: int, owner: str | None) -> None:
    with get_session() as db:
        for index in reversed(range(530)):
            job = _job(index)
            db.add(AppSetting(key=f"web_job:{job['id']}", value=json.dumps(job)))
    with get_session() as db:
        expected = [
            decode_job(row.value)
            for row in db.exec(select(AppSetting).where(AppSetting.key.startswith("web_job:"))).all()
        ]
    expected = [job for job in expected if owner is None or job["owner"] == owner]
    expected.sort(key=lambda job: job["updated_at"], reverse=True)
    assert job_store.list_jobs(limit, owner=owner) == expected[: max(1, min(limit, 500))]


def test_small_job_page_bounds_memory_and_ignores_migrated_duplicate(temp_db: None) -> None:
    import tracemalloc

    current = _job(9)
    job_store.register(current)
    with get_session() as db:
        for i in range(600):
            legacy = _job(i)
            legacy["message"] = "x" * 16384
            db.add(AppSetting(key=f"web_job:{legacy['id']}", value=json.dumps(legacy)))
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        page = job_store.list_jobs(5)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()
    assert page[0] == current
    assert [item["id"] for item in page] == ["job-9", "job-4", "job-14", "job-19", "job-24"]
    assert peak < 6 * 1024 * 1024


def test_same_timestamp_limit_keeps_insertion_order_across_index_keys(temp_db: None) -> None:
    with get_session() as db:
        for index in (99, 19, 49):
            job = _job(index)
            db.add(AppSetting(key=f"web_job:{job['id']}", value=json.dumps(job)))
            db.flush()
    assert job_store.list_jobs(2, owner="alice") == [_job(99), _job(19)]


def test_lookalike_keys_do_not_count_as_jobs_or_media_locks(temp_db: None) -> None:
    from app.core.media_usage import media_in_use

    with get_session() as db:
        db.add(AppSetting(key="web-job:other", value="unrelated"))
        db.add(AppSetting(key="media-usage:other", value="unrelated"))
    job = _job(1)
    job["dedup_key"] = "import"
    assert job_store.register(job) == job
    assert list(job_store.iter_active_jobs()) == job_store.list_jobs() == [job]
    assert not media_in_use()
    with get_session() as db:
        assert db.get(AppSetting, "media-usage:other") is not None


def test_limited_job_list_still_rejects_corruption_outside_visible_page(temp_db: None) -> None:
    with get_session() as db:
        job = _job(1)
        db.add(AppSetting(key=f"web_job:{job['id']}", value=json.dumps(job)))
        db.add(AppSetting(key="web_job:bad", value='{"owner":"bob","updated_at":"1900-01-01"}'))
    with pytest.raises(ValueError, match="字段"):
        job_store.list_jobs(1, owner="alice")


@pytest.mark.parametrize("inside_write", [False, True])
def test_representative_danmaku_uses_one_connection_for_coverage_and_messages(
    temp_db: None, inside_write: bool
) -> None:
    from app.analysis.timeline import representative_danmaku
    from app.db.session import engine

    start = datetime(2026, 10, 30)
    with get_session() as db:
        room = LiveRoom(input_url="same-connection", room_id=123)
        db.add(room)
        db.flush()
        recording = RecordingSession(room_id=room.id)
        db.add(recording)
        db.flush()
        session_id = recording.id
        assert session_id is not None
        db.add_all([Danmaku(session_id=session_id, room_id=123, ts=start, content="好精彩") for _ in range(3)])

    checkouts: list[object] = []

    def observe(connection: object, record: object, proxy: object) -> None:
        checkouts.append(connection)

    event.listen(engine, "checkout", observe)
    try:
        if inside_write:
            with get_session() as db:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                result = representative_danmaku(session_id, start, start + timedelta(seconds=5), db=db)
        else:
            result = representative_danmaku(session_id, start, start + timedelta(seconds=5))
    finally:
        event.remove(engine, "checkout", observe)
    assert len(checkouts) == 1
    assert result and result[0]["count"] == 3


@pytest.mark.parametrize("task_count", [1, 1000])
def test_disabled_auto_approval_uses_one_aggregate_query_without_writes(temp_db: None, task_count: int) -> None:
    from app.pipeline.scheduler import advance_awaiting_review

    with get_session() as db:
        db.add(LiveRoom(id=1, input_url="queue-query", auto_approve=False))
        db.add(RecordingSession(id=1, room_id=1))
        db.add_all(
            [RawSegment(id=index + 1, session_id=1, seq=index, file_path="unused.mp4") for index in range(task_count)]
        )
        db.add_all(
            [
                SegmentTask(id=index + 1, segment_id=index + 1, session_id=1, stage=TaskStatus.AWAITING_REVIEW)
                for index in range(task_count)
            ]
        )
    with _queries() as queries:
        advance_awaiting_review()
    assert len(queries) == 1
    assert queries[0].lstrip().upper().startswith("SELECT")
    with get_session() as db:
        assert (
            len(db.exec(select(SegmentTask).where(SegmentTask.stage == TaskStatus.AWAITING_REVIEW)).all()) == task_count
        )


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        (TaskStatus.RECORDED, TaskStatus.QUEUED_FOR_ANALYSIS),
        (TaskStatus.TRANSCRIBED, TaskStatus.QUEUED_FOR_ANALYSIS),
        (TaskStatus.CANDIDATE_CREATED, TaskStatus.AWAITING_REVIEW),
        (TaskStatus.APPROVED, TaskStatus.APPROVED_WAITING_RENDER),
        (TaskStatus.RENDERED, TaskStatus.AWAITING_PUBLISH_CONFIRMATION),
        (TaskStatus.QUEUED_FOR_TRANS, TaskStatus.TRANSCRIBING),
    ],
)
def test_sqlite_queue_write_locks_before_decision_read(temp_db: None, stage: str, expected: str) -> None:
    with get_session() as db:
        db.add(LiveRoom(id=1, input_url="queue-write", auto_analyze=True, auto_approve=False, auto_render=False))
        db.add(RecordingSession(id=1, room_id=1))
        db.add(RawSegment(id=1, session_id=1, seq=1, file_path="unused.mp4", status="recorded"))
        db.add(SegmentTask(id=1, segment_id=1, session_id=1, stage=stage))
    with _queries() as queries:
        if stage == TaskStatus.QUEUED_FOR_TRANS:
            assert pop_and_claim(stage) is not None
        else:
            advance = {
                TaskStatus.RECORDED: scheduler.advance_recorded,
                TaskStatus.TRANSCRIBED: scheduler.advance_transcribed,
                TaskStatus.CANDIDATE_CREATED: scheduler.advance_candidate,
                TaskStatus.APPROVED: scheduler.advance_approved,
                TaskStatus.RENDERED: scheduler.advance_rendered,
            }
            advance[stage]()
    with get_session() as db:
        assert db.exec(select(SegmentTask)).one().stage == expected
    statements = [sql.strip().upper() for sql in queries]
    begin = statements.index("BEGIN IMMEDIATE")
    write = next(i for i, sql in enumerate(statements) if sql.startswith("UPDATE SEGMENT_TASKS"))
    assert any(sql.startswith("SELECT") and "FROM SEGMENT_TASKS" in sql for sql in statements[begin + 1 : write])


def test_competing_sqlite_claims_consume_one_attempt(temp_db: None) -> None:
    stage = TaskStatus.QUEUED_FOR_TRANS
    with get_session() as db:
        db.add(SegmentTask(id=1, segment_id=1, session_id=1, stage=stage))
    with ThreadPoolExecutor(max_workers=4) as workers:
        claims = [task for task in workers.map(pop_and_claim, [stage] * 4) if task is not None]
    assert len(claims) == 1
    with get_session() as db:
        task = db.exec(select(SegmentTask)).one()
        assert task.attempts == 1
        assert task.lease_token and task.lease_token == claims[0].lease_token
