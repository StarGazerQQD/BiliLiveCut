"""按录制场次聚合高光时间线的回归测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlmodel import select

from app.analysis.session_summary import (
    build_session_timeline_summary,
    claim_pending_session_summary,
    execute_session_summary_claim,
    recover_running_session_summary_requests,
    request_session_timeline_summary,
)
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    HighlightCandidate,
    HighlightEvent,
    HotspotEvent,
    HotspotStatus,
    LiveRoom,
    RawSegment,
    RecordingSession,
    ReviewStatus,
    SegmentTask,
    TaskStatus,
    Transcript,
)
from app.db.session import get_session
from app.models.configuration import save_model_configuration
from app.models.contracts import ConnectionChange, ModelConfigurationChange, ModelRoute
from app.web.services.timeline import get_session_timeline, list_session_timelines
from tests.integration.test_session_summary_recovery import _grounding_reply
from tests.integration.test_structured_llm import response


@pytest.fixture
def summary_model(temp_db: None) -> None:
    save_model_configuration(
        ModelConfigurationChange(
            revision=0,
            connections=[
                ConnectionChange(
                    id="summary", name="总结测试", base_url="https://fixture.invalid/v1", api_key="private-test-key"
                )
            ],
            routes=[
                ModelRoute(
                    id="summary",
                    name="总结测试",
                    connection_id="summary",
                    capability="summary",
                    model="summary-fixture",
                    max_output_tokens=1048576,
                )
            ],
        )
    )


def _seed_timeline() -> int:
    """创建一个含可见与已拒绝节点的录制时间线。"""
    started_at = datetime(2026, 8, 5, 11, 0, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(input_url="timeline", room_id=23771139, uploader_name="测试主播", title="测试直播")
        db.add(room)
        db.flush()
        assert room.id is not None
        session = RecordingSession(
            room_id=room.id,
            status="stopped",
            started_at=started_at,
            ended_at=started_at + timedelta(hours=2),
        )
        db.add(session)
        db.flush()
        assert session.id is not None
        segment = RawSegment(
            session_id=session.id,
            seq=0,
            file_path="timeline_000.ts",
            start_ts=started_at,
            end_ts=started_at + timedelta(minutes=5),
            duration_s=300,
            status="scored",
        )
        db.add(segment)
        db.flush()
        assert segment.id is not None
        db.add(
            Transcript(
                segment_id=segment.id,
                base_text="主播开场介绍挑战规则。",
                final_text="主播开场介绍挑战规则。",
                final_text_source="primary",
            )
        )
        timeline_features = json.dumps(
            {
                "features": {"danmaku": 0.9, "volume": 0.6},
                "timeline": {
                    "analysis_version": 1,
                    "confidence": 0.88,
                    "source_signals": ["弹幕高峰", "音量突增"],
                    "representative_danmaku": [
                        {"text": "笑死", "count": 8},
                        {"text": "名场面", "count": 3},
                    ],
                    "danmaku_lag_s": 7.5,
                    "dynamic_bounds": True,
                    "cross_segment": True,
                },
                "analysis_window": {"segment_id": 1, "precise_transcript": True},
            },
            ensure_ascii=False,
        )
        visible = HighlightCandidate(
            session_id=session.id,
            peak_ts=started_at + timedelta(minutes=45),
            start_ts=started_at + timedelta(minutes=44, seconds=10),
            end_ts=started_at + timedelta(minutes=45, seconds=35),
            rule_score=0.81,
            llm_score=0.93,
            highlight_score=0.87,
            reason="候选梗概",
            features_json=timeline_features,
            dedup_hash="timeline-visible",
        )
        db.add(visible)
        db.flush()
        db.add(
            HighlightEvent(
                candidate_id=visible.id,
                session_id=session.id,
                raw_start_ts=visible.start_ts,
                raw_end_ts=visible.end_ts,
                reason="主播完成关键反转",
                features_json=timeline_features,
                review_status=ReviewStatus.PENDING,
            )
        )
        rejected = HighlightCandidate(
            session_id=session.id,
            peak_ts=started_at + timedelta(minutes=55),
            start_ts=started_at + timedelta(minutes=54),
            end_ts=started_at + timedelta(minutes=56),
            highlight_score=0.7,
            status=CandidateStatus.REJECTED,
            dedup_hash="timeline-rejected",
        )
        db.add(rejected)
        db.flush()
        db.add(
            HighlightEvent(
                candidate_id=rejected.id,
                session_id=session.id,
                raw_start_ts=rejected.start_ts,
                raw_end_ts=rejected.end_ts,
                review_status=ReviewStatus.REJECTED,
                review_by="tester",
            )
        )
        db.add(
            AppSetting(
                key=f"session_reanalysis:{session.id}",
                value=json.dumps({"session_id": session.id, "reason": "session_finalized"}),
            )
        )
        return session.id


def _seed_event_first_hotspots(session_id: int) -> tuple[int, int, int]:
    """增加一个已关联候选热点、一个仅时间线热点和两个不可见终态别名。"""
    with get_session() as db:
        candidate = db.exec(
            select(HighlightCandidate)
            .where(HighlightCandidate.session_id == session_id, HighlightCandidate.status != CandidateStatus.REJECTED)
            .order_by(HighlightCandidate.id.asc())
        ).first()
        assert candidate is not None and candidate.id is not None
        linked = HotspotEvent(
            event_key="timeline-hotspot-linked",
            session_id=session_id,
            start_ts=candidate.start_ts,
            peak_ts=candidate.peak_ts,
            end_ts=candidate.end_ts,
            status=HotspotStatus.CONFIRMED,
            heat_score=0.91,
            clip_score=0.87,
            semantic_confidence=0.82,
            evidence_coverage=0.88,
            title="主播完成关键反转",
            summary="主播在挑战中完成关键反转，观众反应明显。",
            category="gameplay",
            features_json=json.dumps(
                {
                    "detector_version": "event-first-v1",
                    "ticks": [{"modality_scores": {"danmaku": 0.9, "audio": 0.7, "sensevoice": 0.6}}],
                    "event_lifecycle": {"version": 1},
                    "event_clip_score": {"components": {"reaction": 0.85}},
                },
                ensure_ascii=False,
            ),
            representative_danmaku_json=json.dumps(
                [{"text": "这波反转绝了", "count": 6, "role": "information"}],
                ensure_ascii=False,
            ),
            candidate_id=candidate.id,
        )
        db.add(linked)
        db.flush()
        assert linked.id is not None
        standalone = HotspotEvent(
            event_key="timeline-hotspot-only",
            session_id=session_id,
            start_ts=candidate.peak_ts - timedelta(minutes=16),
            peak_ts=candidate.peak_ts - timedelta(minutes=15),
            end_ts=candidate.peak_ts - timedelta(minutes=14),
            status=HotspotStatus.CONFIRMED,
            heat_score=0.76,
            clip_score=0.34,
            semantic_confidence=0.45,
            evidence_coverage=0.72,
            title="观众热议新的挑战话题",
            summary="弹幕与音频反应同步升高，但成片分未达到房间阈值。",
            category="discussion",
            features_json=json.dumps(
                {
                    "detector_version": "event-first-v1",
                    "ticks": [{"modality_scores": {"danmaku": 0.8, "audio": 0.65, "sensevoice": 0.4}}],
                    "event_lifecycle": {"version": 1},
                    "event_clip_score": {"components": {"reaction": 0.71}},
                },
                ensure_ascii=False,
            ),
            representative_danmaku_json=json.dumps(
                [
                    {"text": "这个挑战真的能成功吗", "count": 4, "role": "information"},
                    {"text": "？？？", "count": 9, "role": "reaction"},
                ],
                ensure_ascii=False,
            ),
        )
        db.add(standalone)
        db.flush()
        assert standalone.id is not None
        db.add(
            HotspotEvent(
                event_key="timeline-hotspot-merged",
                session_id=session_id,
                start_ts=standalone.start_ts,
                peak_ts=standalone.peak_ts,
                end_ts=standalone.end_ts,
                status=HotspotStatus.MERGED,
                merged_into_id=standalone.id,
            )
        )
        db.add(
            HotspotEvent(
                event_key="timeline-hotspot-dismissed",
                session_id=session_id,
                start_ts=standalone.start_ts,
                peak_ts=standalone.peak_ts,
                end_ts=standalone.end_ts,
                status=HotspotStatus.DISMISSED,
            )
        )
        return linked.id, standalone.id, candidate.id


def _seed_current_linked_hotspots(session_id: int) -> tuple[int, int]:
    """为当前严格数据模型创建可见与已拒绝候选各自的一等热点。"""
    with get_session() as db:
        candidates = db.exec(
            select(HighlightCandidate)
            .where(HighlightCandidate.session_id == session_id)
            .order_by(HighlightCandidate.id.asc())
        ).all()
        assert len(candidates) == 2
        visible, rejected = candidates
        assert visible.id is not None and rejected.id is not None
        visible_hotspot = HotspotEvent(
            event_key="timeline-current-visible",
            session_id=session_id,
            start_ts=visible.start_ts,
            peak_ts=visible.peak_ts,
            end_ts=visible.end_ts,
            status=HotspotStatus.CONFIRMED,
            heat_score=0.91,
            clip_score=0.87,
            semantic_confidence=0.88,
            evidence_coverage=0.9,
            title="主播完成关键反转",
            summary="主播完成关键反转",
            features_json=json.dumps(
                {
                    "detector_version": "event-first-v1",
                    "ticks": [{"modality_scores": {"danmaku": 0.9, "audio": 0.6}}],
                    "event_lifecycle": {"version": 1},
                },
                ensure_ascii=False,
            ),
            representative_danmaku_json=json.dumps(
                [{"text": "笑死", "count": 8}, {"text": "名场面", "count": 3}],
                ensure_ascii=False,
            ),
            candidate_id=visible.id,
        )
        rejected_hotspot = HotspotEvent(
            event_key="timeline-current-rejected",
            session_id=session_id,
            start_ts=rejected.start_ts,
            peak_ts=rejected.peak_ts,
            end_ts=rejected.end_ts,
            status=HotspotStatus.CONFIRMED,
            heat_score=0.7,
            clip_score=0.7,
            candidate_id=rejected.id,
        )
        db.add(visible_hotspot)
        db.add(rejected_hotspot)
        db.flush()
        assert visible_hotspot.id is not None and rejected_hotspot.id is not None
        return visible_hotspot.id, rejected_hotspot.id


def test_session_timeline_exposes_gmt8_summary_danmaku_and_provenance(temp_db: None) -> None:
    """时间点必须同时具备本地钟点、梗概、弹幕、来源信号和可核查评分。"""
    session_id = _seed_timeline()
    _seed_current_linked_hotspots(session_id)

    payload = get_session_timeline(session_id)

    assert payload["timezone"] == "GMT+8"
    assert payload["session"]["source_label"] == "测试主播 · 房间 23771139"
    assert payload["session"]["processing_state"] == "finalizing"
    assert payload["counts"] == {
        "visible": 1,
        "rejected": 1,
        "total": 2,
        "hotspots": 2,
        "hotspot_only": 0,
        "candidates": 2,
    }
    assert len(payload["points"]) == 1
    point = payload["points"][0]
    assert point["clock_gmt8"] == "19:45:00"
    assert point["summary"] == "主播完成关键反转"
    assert point["representative_danmaku"] == [
        {"text": "笑死", "count": 8},
        {"text": "名场面", "count": 3},
    ]
    assert point["source_signals"] == ["弹幕高峰", "音频信号"]
    assert point["confidence"] == 0.88
    assert point["provenance"]["cross_segment"] is True
    assert point["provenance"]["event_version"] == 1
    assert point["review_url"].endswith(f"/{point['candidate_id']}")


def test_session_timeline_can_include_rejected_nodes_and_list_overview(temp_db: None) -> None:
    """默认隐藏终态拒绝节点，但显式查询与场次概览应保留拒绝统计。"""
    session_id = _seed_timeline()
    _seed_current_linked_hotspots(session_id)

    overview = list_session_timelines()
    expanded = get_session_timeline(session_id, include_rejected=True)

    assert len(overview) == 1
    assert overview[0]["highlight_count"] == 1
    assert overview[0]["rejected_count"] == 1
    assert overview[0]["started_at_gmt8"].startswith("2026-08-05T19:00:00")
    assert len(expanded["points"]) == 2
    assert sum(1 for point in expanded["points"] if point["rejected"]) == 1


def test_session_timeline_preserves_legacy_candidate_identity_and_rejections(temp_db: None) -> None:
    """旧链结果仍可检索，不能伪造热点身份或丢失拒绝统计。"""
    session_id = _seed_timeline()

    overview = list_session_timelines()
    payload = get_session_timeline(session_id, include_rejected=True)

    assert overview[0]["timeline_count"] == 2
    assert overview[0]["highlight_count"] == 1
    assert overview[0]["rejected_count"] == 1
    assert len(payload["points"]) == 2
    assert all(point["hotspot_event_id"] is None for point in payload["points"])
    assert all(point["review_url"] == f"/review/{point['candidate_id']}" for point in payload["points"])
    assert len({point["key"] for point in payload["points"]}) == 2
    assert payload["counts"] == {
        "visible": 1,
        "rejected": 1,
        "total": 2,
        "hotspots": 0,
        "hotspot_only": 0,
        "candidates": 2,
    }


@pytest.mark.parametrize("missing", [True, False])
def test_incomplete_review_link_keeps_hotspot_without_review_actions(temp_db: None, missing: bool) -> None:
    session_id = _seed_timeline()
    linked_id, _, candidate_id = _seed_event_first_hotspots(session_id)
    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).one()
        if missing:
            db.delete(event)
        else:
            event.session_id = session_id + 1
    overview = list_session_timelines()[0]
    timeline = get_session_timeline(session_id)
    assert overview["candidate_count"] == timeline["counts"]["candidates"] == 1
    assert overview["hotspot_only_count"] == timeline["counts"]["hotspot_only"] == 2
    assert overview["rejected_count"] == timeline["counts"]["rejected"] == 1
    assert overview["pending_review_count"] == 0
    linked = next(point for point in timeline["points"] if point["hotspot_event_id"] == linked_id)
    assert linked["event_id"] is linked["candidate_id"] is None
    assert linked["review_url"] is linked["preview_url"] is None

    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        assert candidate is not None
        candidate.status = CandidateStatus.REJECTED
    assert list_session_timelines()[0]["rejected_count"] == 2
    assert all(point["hotspot_event_id"] != linked_id for point in get_session_timeline(session_id)["points"])
    restored = get_session_timeline(session_id, include_rejected=True)
    assert restored["counts"]["rejected"] == 2
    assert next(point for point in restored["points"] if point["hotspot_event_id"] == linked_id)["rejected"]


def test_event_first_timeline_keeps_hotspots_without_candidates_and_avoids_linked_duplicates(
    temp_db: None,
) -> None:
    """活动热点应成为主时间线；低于阈值仍可见，已关联候选不得重复显示。"""
    session_id = _seed_timeline()
    linked_id, standalone_id, candidate_id = _seed_event_first_hotspots(session_id)

    overview = list_session_timelines()
    payload = get_session_timeline(session_id)

    assert overview[0]["hotspot_count"] == 2
    assert overview[0]["hotspot_only_count"] == 1
    assert overview[0]["timeline_count"] == 3
    assert overview[0]["highlight_count"] == 1
    assert payload["counts"] == {
        "visible": 2,
        "rejected": 1,
        "total": 3,
        "hotspots": 2,
        "hotspot_only": 1,
        "candidates": 2,
    }
    assert len(payload["points"]) == 2
    linked = next(point for point in payload["points"] if point["hotspot_event_id"] == linked_id)
    standalone = next(point for point in payload["points"] if point["hotspot_event_id"] == standalone_id)
    assert linked["candidate_id"] == candidate_id
    assert linked["review_url"] == f"/review/{candidate_id}"
    assert sum(point["candidate_id"] == candidate_id for point in payload["points"]) == 1
    assert standalone["candidate_id"] is None
    assert standalone["review_url"] is None
    assert standalone["title"] == "观众热议新的挑战话题"
    assert standalone["clip_score"] == 0.34
    assert standalone["representative_danmaku"] == [
        {"text": "这个挑战真的能成功吗", "count": 4},
        {"text": "？？？", "count": 9},
    ]
    assert standalone["source_signals"] == ["弹幕高峰", "音频信号", "SenseVoice"]
    assert standalone["provenance"]["event_key"] == "timeline-hotspot-only"
    assert all(point["hotspot_event_id"] not in {None} for point in payload["points"])


def test_whole_session_summary_analyzes_all_final_asr_once_in_time_order(
    summary_model: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """整场总结一次综合全部原文，独立核验通过后保存。"""
    session_id = _seed_timeline()
    with get_session() as db:
        pending = db.get(AppSetting, f"session_reanalysis:{session_id}")
        assert pending is not None
        db.delete(pending)
        later_segment = RawSegment(
            session_id=session_id,
            seq=1,
            file_path=r"D:\recordings\timeline_001.ts",
            start_ts=datetime(2026, 8, 5, 11, 5, tzinfo=UTC),
            end_ts=datetime(2026, 8, 5, 11, 10, tzinfo=UTC),
            duration_s=300,
            status="scored",
        )
        db.add(later_segment)
        db.flush()
        assert later_segment.id is not None
        db.add(
            Transcript(
                segment_id=later_segment.id,
                base_text="挑战中途出现反转，主播最终成功。",
                final_text="挑战中途出现反转，主播最终成功。",
                auxiliary_json=json.dumps({"segment_summary": "不得进入整场分析的分段摘要"}, ensure_ascii=False),
                final_text_source="review",
            )
        )

    prompts: list[str] = []

    checks: list[httpx.Request] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if checked := _grounding_reply(request):
            checks.append(request)
            return checked
        prompt = json.loads(request.content)["messages"][0]["content"]
        prompts.append(prompt)
        return httpx.Response(
            200, json=response('{"summary":"19:00:00 主播先介绍挑战规则，19:05:00 挑战反转并成功。"}')
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    result = build_session_timeline_summary(session_id)

    assert result["source"] == "llm"
    assert result["analysis_basis"] == "full_session_asr"
    assert result["transcript_count"] == 2
    assert result["summary"] == "19:00:00 主播先介绍挑战规则，19:05:00 挑战反转并成功。"
    assert len(prompts) == len(checks) == 1
    blocks = json.loads(prompts[0].split("整场 ASR：\n", 1)[1].split("\n覆盖情况（", 1)[0])
    assert [block["source_file"] for block in blocks] == ["timeline_000.ts", "timeline_001.ts"]
    assert [block["start_at"] for block in blocks] == ["2026-08-05T19:00:00+08:00", "2026-08-05T19:05:00+08:00"]
    assert "主播开场介绍挑战规则" in prompts[0]
    assert "挑战中途出现反转" in prompts[0]
    assert "候选梗概" not in prompts[0]
    assert "不得进入整场分析的分段摘要" not in prompts[0]
    assert "只调用一次分析" in prompts[0]
    assert "不得把各个 ASR 块分别摘抄后直接拼接" in prompts[0]


def test_whole_session_summary_waits_for_final_analysis_and_retries_empty_llm_result(
    summary_model: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """请求应等待分析稳定；LLM 空结果不得降级为摘要拼接。"""
    from app.analysis import llm

    session_id = _seed_timeline()
    with get_session() as db:
        pending = db.get(AppSetting, f"session_reanalysis:{session_id}")
        assert pending is not None
        db.delete(pending)
        task = SegmentTask(
            segment_id=db.exec(select(RawSegment.id).where(RawSegment.session_id == session_id)).first(),
            session_id=session_id,
            stage=TaskStatus.ANALYZING,
            pipeline_key="summary-wait-pipeline",
        )
        db.add(task)

    assert request_session_timeline_summary(session_id, reason="test", force=True) is True
    assert claim_pending_session_summary() is None

    with get_session() as db:
        task = db.exec(select(SegmentTask).where(SegmentTask.session_id == session_id)).first()
        assert task is not None
        task.stage = TaskStatus.COMPLETED
        db.add(task)

    monkeypatch.setattr(llm, "call_text", lambda *_args, **_kwargs: None)
    claim = claim_pending_session_summary()
    assert claim is not None
    assert execute_session_summary_claim(claim) is False

    payload = get_session_timeline(session_id)
    summary = payload["whole_session_summary"]
    assert summary["status"] == "pending"
    assert summary["source"] is None
    with get_session() as db:
        request = db.get(AppSetting, f"session_timeline_summary_request:{session_id}")
        assert request is not None
        request_payload = json.loads(request.value)
    assert request_payload["attempts"] == 1
    assert "未返回有效 summary" in request_payload["last_error"]


@pytest.mark.parametrize("mode", ["replaced", "cancelled", "completed"])
def test_summary_cancellation_only_requeues_current_running_claim(summary_model: None, mode: str) -> None:
    from loguru import logger

    from app.core.cancellation import cancellation_scope

    session_id = _seed_timeline()
    key = f"session_timeline_summary_request:{session_id}"
    with get_session() as db:
        db.delete(db.get_one(AppSetting, f"session_reanalysis:{session_id}"))
        if mode == "completed":
            for transcript in db.exec(select(Transcript)):
                transcript.base_text = transcript.final_text = ""
    assert request_session_timeline_summary(session_id, reason="old", force=True)
    claim = claim_pending_session_summary()
    assert claim is not None
    if mode == "replaced":
        assert request_session_timeline_summary(session_id, reason="new", force=True)
    elif mode == "completed":
        assert execute_session_summary_claim(claim)
    with get_session() as db:
        before = db.get_one(AppSetting, key).value

    messages: list[str] = []
    sink = logger.add(messages.append, format="{level} {message}", filter="app.analysis.session_summary")
    try:
        with cancellation_scope(lambda: mode == "cancelled"):
            assert not execute_session_summary_claim(claim)
    finally:
        logger.remove(sink)
    with get_session() as db:
        current = db.get_one(AppSetting, key).value
    if mode == "cancelled":
        payload = json.loads(current)
        assert payload["status"] == "pending" and payload["attempts"] == 0
        assert payload["request_id"] != claim.request_id
    else:
        assert current == before
    assert any(line.startswith("INFO ") and "取消" in line for line in messages)
    assert not any(line.startswith("ERROR ") for line in messages)


@pytest.mark.parametrize("after_write_lock", [False, True])
def test_summary_shutdown_preserves_attempts_and_revokes_claim(summary_model: None, after_write_lock: bool) -> None:
    from sqlalchemy import event

    from app.core.cancellation import shutdown_event

    session_id = _seed_timeline()
    with get_session() as db:
        pending = db.get(AppSetting, f"session_reanalysis:{session_id}")
        assert pending is not None
        db.delete(pending)
        if after_write_lock:
            for transcript in db.exec(select(Transcript)).all():
                transcript.base_text = transcript.final_text = ""
                db.add(transcript)
    assert request_session_timeline_summary(session_id, reason="shutdown-test", force=True)
    claim = claim_pending_session_summary()
    assert claim is not None
    with get_session() as db:
        row = db.get(AppSetting, f"session_timeline_summary_request:{session_id}")
        assert row is not None
        payload = json.loads(row.value)
        payload["attempts"] = 2
        row.value = json.dumps(payload)
        db.add(row)
        engine = db.get_bind()

    def shutdown_after_begin(
        connection: object, cursor: object, statement: str, parameters: object, context: object, many: bool
    ) -> None:
        if statement == "BEGIN IMMEDIATE":
            shutdown_event.set()

    if after_write_lock:
        event.listen(engine, "after_cursor_execute", shutdown_after_begin)
    else:
        shutdown_event.set()
    try:
        assert execute_session_summary_claim(claim) is False
    finally:
        if after_write_lock:
            event.remove(engine, "after_cursor_execute", shutdown_after_begin)
        shutdown_event.clear()
    with get_session() as db:
        row = db.get(AppSetting, f"session_timeline_summary_request:{session_id}")
        assert row is not None
        payload = json.loads(row.value)
        assert payload["status"] == "pending" and payload["attempts"] == 2
        assert payload["request_id"] != claim.request_id
        assert db.get(AppSetting, f"session_timeline_summary:{session_id}") is None


def test_timeline_view_does_not_enqueue_missing_summary_for_finished_session(temp_db: None) -> None:
    """查看历史场次仅报告缺失，不能隐式排队产生计费调用。"""
    session_id = _seed_timeline()
    with get_session() as db:
        pending = db.get(AppSetting, f"session_reanalysis:{session_id}")
        assert pending is not None
        db.delete(pending)

    payload = get_session_timeline(session_id)

    assert payload["whole_session_summary"]["status"] == "unconfigured"
    with get_session() as db:
        row = db.get(AppSetting, f"session_timeline_summary_request:{session_id}")
        assert row is None


def test_whole_session_summary_recovers_running_request_and_rejects_stale_claim(
    summary_model: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重启应恢复运行请求，强制重生成后旧线程不得覆盖新请求。"""
    from app.analysis import session_summary

    session_id = _seed_timeline()
    with get_session() as db:
        pending = db.get(AppSetting, f"session_reanalysis:{session_id}")
        assert pending is not None
        db.delete(pending)

    assert request_session_timeline_summary(session_id, reason="first", force=True) is True
    stale_claim = claim_pending_session_summary()
    assert stale_claim is not None
    assert recover_running_session_summary_requests() == 1
    recovered_claim = claim_pending_session_summary()
    assert recovered_claim is not None
    assert recovered_claim.session_id == stale_claim.session_id
    assert recovered_claim.request_id != stale_claim.request_id

    assert request_session_timeline_summary(session_id, reason="new-version", force=True) is True
    monkeypatch.setattr(
        session_summary,
        "build_session_timeline_summary",
        lambda _session_id, **_kwargs: {
            "version": 2,
            "session_id": session_id,
            "analysis_basis": "full_session_asr",
            "transcript_signature": "stale",
            "transcript_count": 1,
            "character_count": 10,
            "source": "llm",
            "summary": "旧线程结果",
            "generated_at": datetime.now(UTC).isoformat(),
        },
    )

    assert execute_session_summary_claim(recovered_claim) is False
    with get_session() as db:
        request = db.get(AppSetting, f"session_timeline_summary_request:{session_id}")
        result = db.get(AppSetting, f"session_timeline_summary:{session_id}")
        assert request is not None
        assert json.loads(request.value)["reason"] == "new-version"
        assert result is None


def test_whole_session_summary_stops_retrying_after_three_failures(
    summary_model: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """整场总结执行异常最多重试三次，之后保留可见失败状态。"""
    from app.analysis import session_summary

    session_id = _seed_timeline()
    with get_session() as db:
        pending = db.get(AppSetting, f"session_reanalysis:{session_id}")
        assert pending is not None
        db.delete(pending)

    assert request_session_timeline_summary(session_id, reason="retry-test", force=True) is True

    def fail_summary(_session_id: int, **_kwargs: object) -> dict[str, object]:
        raise RuntimeError("模拟总结故障")

    monkeypatch.setattr(session_summary, "build_session_timeline_summary", fail_summary)
    for attempt in range(1, 4):
        if attempt > 1:
            with get_session() as db:
                row = db.get(AppSetting, f"session_timeline_summary_request:{session_id}")
                assert row is not None
                payload = json.loads(row.value)
                payload["next_retry_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
                row.value = json.dumps(payload, ensure_ascii=False)
                db.add(row)
        claim = claim_pending_session_summary()
        assert claim is not None
        assert execute_session_summary_claim(claim) is False

    with get_session() as db:
        row = db.get(AppSetting, f"session_timeline_summary_request:{session_id}")
        assert row is not None
        payload = json.loads(row.value)
    assert payload["status"] == "failed"
    assert payload["attempts"] == 3
    assert "模拟总结故障" in payload["last_error"]
    assert claim_pending_session_summary() is None
