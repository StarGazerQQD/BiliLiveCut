"""场次重分析与人工转写纠错回归测试。"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType

import pytest
from sqlmodel import select

from app.analysis.reanalysis import (
    process_pending_session_reanalyses,
    queue_session_reanalysis,
    request_session_reanalysis,
)
from app.analysis.reanalysis_targets import ReanalysisSelection, preview_reanalysis
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    HighlightCandidate,
    HighlightEvent,
    HotspotEvent,
    LiveRoom,
    RawSegment,
    RecordingSession,
    ReviewStatus,
    SegmentTask,
    TaskStatus,
    Transcript,
)
from app.db.session import get_session
from app.pipeline.task_context import event_first_context, update_event_first_context
from app.web.services.transcripts import (
    TranscriptRetranscribeConflict,
    _clean_alias_term,
    correct_transcript,
    derive_aliases_from_correction,
    list_transcripts,
)


def _seed_session(*, auto_analyze: bool = False) -> tuple[int, int, int, int]:
    """创建两段带自动/人工候选的录制会话。"""
    base = datetime(2026, 8, 5, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(input_url="1", room_id=1, auto_analyze=auto_analyze)
        db.add(room)
        db.flush()
        session = RecordingSession(
            room_id=room.id, status="stopped", started_at=base, ended_at=base + timedelta(minutes=10)
        )
        db.add(session)
        db.flush()
        segment_ids: list[int] = []
        candidate_ids: list[int] = []
        for seq in range(2):
            segment = RawSegment(
                session_id=session.id,
                seq=seq,
                file_path=f"{seq}.ts",
                start_ts=base + timedelta(minutes=5 * seq),
                end_ts=base + timedelta(minutes=5 * (seq + 1)),
                duration_s=300,
                status="transcribed",
            )
            db.add(segment)
            db.flush()
            transcript = Transcript(segment_id=segment.id, final_text=f"第{seq}段转写")
            db.add(transcript)
            candidate = HighlightCandidate(
                session_id=session.id,
                peak_ts=segment.start_ts + timedelta(seconds=60),
                start_ts=segment.start_ts + timedelta(seconds=40),
                end_ts=segment.start_ts + timedelta(seconds=80),
                status=CandidateStatus.PENDING,
                dedup_hash=f"candidate-{seq}",
            )
            db.add(candidate)
            db.flush()
            event = HighlightEvent(
                candidate_id=candidate.id,
                session_id=session.id,
                segment_id=segment.id,
                raw_start_ts=candidate.start_ts,
                raw_end_ts=candidate.end_ts,
                review_status=ReviewStatus.PENDING,
                review_by="auto" if seq == 0 else "human-reviewer",
            )
            db.add(event)
            db.flush()
            task = SegmentTask(
                segment_id=segment.id,
                session_id=session.id,
                candidate_id=candidate.id,
                event_id=event.id,
                stage=TaskStatus.AWAITING_REVIEW,
                pipeline_key=f"pipeline:{segment.id}",
            )
            db.add(task)
            segment_ids.append(segment.id)
            candidate_ids.append(candidate.id)
        return session.id, segment_ids[0], candidate_ids[0], candidate_ids[1]


def test_reset_uses_uncommitted_local_room_in_same_transaction(temp_db: None) -> None:
    from sqlalchemy import event

    from app.analysis.reanalysis import _reset_task

    session_id, segment_id, _, _ = _seed_session()
    with get_session() as db:
        room = db.get(LiveRoom, db.get(RecordingSession, session_id).room_id)
        room.platform = "local"
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == segment_id)).one()
        task.context_json = "{}"
        db.flush()
        pool = db.get_bind().pool
        checkouts: list[object] = []

        def record(connection: object, *args: object) -> None:
            checkouts.append(connection)

        event.listen(pool, "checkout", record)
        try:
            _reset_task(db, task, reason="test", rerun_asr=True)
        finally:
            event.remove(pool, "checkout", record)
        assert not checkouts
        assert event_first_context(task.context_json)["analysis_pass"] == "candidate"


def test_reanalysis_retains_auto_identity_and_preserves_human_result(temp_db: None) -> None:
    """排队保留自动候选、事件及任务关联，人工审核记录不改变。"""
    session_id, first_segment_id, auto_candidate_id, human_candidate_id = _seed_session()

    result = queue_session_reanalysis(session_id, reason="threshold_changed")

    assert result.queued == 1
    assert result.preserved == 1
    with get_session() as db:
        assert db.get(HighlightCandidate, auto_candidate_id) is not None
        assert db.get(HighlightCandidate, human_candidate_id) is not None
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == first_segment_id)).one()
        assert task.stage == TaskStatus.QUEUED_FOR_ANALYSIS
        assert task.candidate_id == auto_candidate_id
        assert db.get(HighlightEvent, task.event_id).candidate_id == auto_candidate_id
        assert json.loads(task.context_json)["reanalysis"]["preserve_identity"] is True
        assert not event_first_context(task.context_json)  # 历史分段评分入口不被强制迁移。


@pytest.mark.parametrize("key", ["chronicle:7", "library:1:chronicle:7"])
def test_chronicle_does_not_lock_or_expand_segment_reanalysis(temp_db: None, key: str) -> None:
    sid, segment_id, auto_id, human_id = _seed_session()
    with get_session() as db:
        candidate = db.get_one(HighlightCandidate, auto_id)
        synthetic = HighlightCandidate(
            session_id=sid,
            dedup_hash=key,
            start_ts=candidate.start_ts,
            end_ts=candidate.end_ts,
            peak_ts=candidate.peak_ts,
            status=CandidateStatus.CLIPPED,
        )
        db.add(synthetic)
        db.flush()
        event = HighlightEvent(
            candidate_id=synthetic.id,
            session_id=sid,
            segment_id=segment_id,
            review_by="manual",
            review_status=ReviewStatus.IN_COLLECTION,
        )
        db.add(event)
        db.flush()
        eid = event.id
        assert eid is not None
    with get_session() as db:
        preview = preview_reanalysis(db, ReanalysisSelection(session_id=sid))
        assert preview["total"] == 2
        assert {item["candidate_id"]: item["protection"] for item in preview["targets"]} == {
            auto_id: None,
            human_id: "human_decision",
        }
    result = queue_session_reanalysis(sid, reason="threshold_changed")
    assert result.queued == result.preserved == 1
    with get_session() as db:
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == segment_id)).one()
        assert task.candidate_id == auto_id and task.stage == TaskStatus.QUEUED_FOR_ANALYSIS
        assert db.get_one(HighlightEvent, eid).review_status == ReviewStatus.IN_COLLECTION


def test_reanalysis_retains_previous_hotspot_results_until_valid_replacement(temp_db: None) -> None:
    session_id, first_segment_id, auto_candidate_id, human_candidate_id = _seed_session()
    metadata = {
        "detector_feature": "keep",
        "event_enrichment": {"source": "fallback", "detector_semantic_confidence": 0.3},
        "event_clip_score": {"detector_clip_score": 0.8},
    }
    with get_session() as db:
        segments = db.exec(select(RawSegment).where(RawSegment.session_id == session_id).order_by(RawSegment.seq)).all()
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == first_segment_id)).one()
        task.context_json = update_event_first_context(None, analysis_pass="candidate", asr_evidence_state="available")
        db.add(task)
        start = segments[0].start_ts
        assert start is not None
        for key, offset, duration, candidate_id in [
            ("auto", 40, 40, auto_candidate_id),
            ("human", 340, 40, human_candidate_id),
            ("unlinked-human-range", 350, 20, None),
            ("cross-protected", 280, 60, None),
        ]:
            db.add(
                HotspotEvent(
                    session_id=session_id,
                    event_key=key,
                    start_ts=start + timedelta(seconds=offset),
                    end_ts=start + timedelta(seconds=offset + duration),
                    peak_ts=start + timedelta(seconds=offset + 10),
                    status="confirmed",
                    candidate_id=candidate_id,
                    semantic_confidence=0.7,
                    clip_score=0.4,
                    title=key,
                    features_json=json.dumps(metadata),
                )
            )
    result = queue_session_reanalysis(session_id, reason="llm_enabled")
    assert result.queued == result.preserved == 1
    with get_session() as db:
        events = {event.event_key: event for event in db.exec(select(HotspotEvent)).all()}
        automatic = events.pop("auto")
        assert automatic.candidate_id == auto_candidate_id
        assert json.loads(automatic.features_json) == metadata
        assert automatic.semantic_confidence == 0.7 and automatic.clip_score == 0.4
        for event in events.values():
            assert json.loads(event.features_json) == metadata
            assert event.semantic_confidence == 0.7 and event.clip_score == 0.4
        assert events["human"].candidate_id == human_candidate_id
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == first_segment_id)).one()
        assert event_first_context(task.context_json)["analysis_pass"] == "candidate"
        assert event_first_context(task.context_json)["asr_evidence_state"] == "available"


def test_existing_tasks_do_not_authorize_automatic_reanalysis_or_expand_a_manual_request(temp_db: None) -> None:
    sid, segment_id, _, _ = _seed_session()
    with get_session() as db:
        assert not db.exec(select(LiveRoom)).one().auto_analyze
        transcript_id = db.exec(select(Transcript.id).where(Transcript.segment_id == segment_id)).one()
    result = correct_transcript(transcript_id, "已校正", actor="tester", learn_dictionary=False)
    assert result["reanalysis"] == {"session_id": sid, "requested": False}
    key = f"session_reanalysis:{sid}"
    with get_session() as db:
        saved = db.get_one(Transcript, transcript_id)
        assert saved.final_text == "已校正" and saved.final_text_source == "manual"
        assert db.get(AppSetting, key) is None
        assert db.get(AppSetting, f"session_timeline_summary_request:{sid}") is None
    assert request_session_reanalysis(sid, reason="manual", explicit=True)
    with get_session() as db:
        previous = db.get_one(AppSetting, key).value
    assert not request_session_reanalysis(sid, reason="session_finalized", retranscribe=True)
    with get_session() as db:
        assert db.get_one(AppSetting, key).value == previous
    assert process_pending_session_reanalyses()[0].queued == 1


def test_persisted_final_reanalysis_waits_for_old_pipeline_then_runs(temp_db: None) -> None:
    """下播收尾请求应跨轮询持久化，并在旧分析稳定后一次性重排。"""
    session_id, first_segment_id, auto_candidate_id, human_candidate_id = _seed_session(auto_analyze=True)
    with get_session() as db:
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == first_segment_id)).one()
        task.stage = TaskStatus.ANALYZING
        task.claimed_by = "old-worker"
        db.add(task)

    assert request_session_reanalysis(session_id, reason="session_finalized") is True
    assert process_pending_session_reanalyses() == []
    with get_session() as db:
        assert db.get(AppSetting, f"session_reanalysis:{session_id}") is not None
        assert db.get(AppSetting, f"session_timeline_summary_request:{session_id}") is not None
        assert db.get(HighlightCandidate, auto_candidate_id) is not None
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == first_segment_id)).one()
        task.stage = TaskStatus.AWAITING_REVIEW
        task.claimed_by = None
        db.add(task)

    completed = process_pending_session_reanalyses()

    assert len(completed) == 1
    assert completed[0].queued == 1
    assert completed[0].preserved == 1
    with get_session() as db:
        assert db.get(AppSetting, f"session_reanalysis:{session_id}") is None
        assert db.get(HighlightCandidate, auto_candidate_id) is not None
        assert db.get(HighlightCandidate, human_candidate_id) is not None


def test_reanalysis_waits_for_analysis_retry_but_not_render_retry(temp_db: None) -> None:
    """只有可能写入旧分析结果的失败重试才应阻塞最终重分析。"""
    session_id, first_segment_id, auto_candidate_id, _human_candidate_id = _seed_session(auto_analyze=True)
    key = f"session_reanalysis:{session_id}"
    with get_session() as db:
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == first_segment_id)).one()
        task.stage = TaskStatus.TRANSIENT_FAILED
        task.failed_stage = TaskStatus.ANALYZING
        db.add(task)

    assert request_session_reanalysis(session_id, reason="model_changed") is True
    assert process_pending_session_reanalyses() == []
    with get_session() as db:
        assert db.get(AppSetting, key) is not None
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == first_segment_id)).one()
        task.failed_stage = TaskStatus.RENDERING
        db.add(task)

    completed = process_pending_session_reanalyses()

    assert len(completed) == 1
    with get_session() as db:
        assert db.get(AppSetting, key) is None
        assert db.get(HighlightCandidate, auto_candidate_id) is not None


def test_reanalysis_never_partially_resets_when_any_task_is_active(temp_db: None) -> None:
    """存在活跃旧任务时必须整场等待，不能产生新旧分析版本混合。"""
    session_id, first_segment_id, auto_candidate_id, human_candidate_id = _seed_session()
    with get_session() as db:
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == first_segment_id)).one()
        task.stage = TaskStatus.ANALYZING
        db.add(task)

    result = queue_session_reanalysis(session_id, reason="dictionary_changed")

    assert result.queued == 0
    assert result.skipped_active == 1
    with get_session() as db:
        assert db.get(HighlightCandidate, auto_candidate_id) is not None
        assert db.get(HighlightCandidate, human_candidate_id) is not None


def test_alias_learning_releases_writer_and_detects_competing_edit(temp_db: None, tmp_path: Path) -> None:
    sid, *_ = _seed_session()
    row = list_transcripts(session_id=sid)[0]
    calls = 0

    def observe(frame: FrameType, event: str, arg: object) -> None:
        nonlocal calls
        if event != "call" or frame.f_code is not derive_aliases_from_correction.__code__:
            return
        calls += 1
        with closing(sqlite3.connect(tmp_path / "test.db", timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE transcripts SET final_text=? WHERE id=?", ("并发校正", row["id"]))
            writer.commit()

    previous = sys.getprofile()
    try:
        sys.setprofile(observe)
        correct_transcript(row["id"], "片段校正", scope="segment", expected_revision=row["revision"])
        correct_transcript(row["id"], "禁用学习", learn_dictionary=False)
        assert calls == 0
        with pytest.raises(TranscriptRetranscribeConflict, match="草稿仍保留"):
            correct_transcript(row["id"], "不能覆盖")
    finally:
        sys.setprofile(previous)
    assert calls == 1
    with get_session() as db:
        assert db.get_one(Transcript, row["id"]).final_text == "并发校正"


def test_manual_transcript_correction_learns_room_alias_and_requeues_analysis(temp_db: None) -> None:
    """人工纠错应绑定直播间词典，并保留人工文本只重跑分析。"""
    base = datetime(2026, 8, 5, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(input_url="2", room_id=2, auto_analyze=True)
        db.add(room)
        db.flush()
        room_id = room.id
        session = RecordingSession(
            room_id=room.id, status="stopped", started_at=base, ended_at=base + timedelta(minutes=5)
        )
        db.add(session)
        db.flush()
        segment = RawSegment(
            session_id=session.id,
            seq=0,
            file_path="0.ts",
            start_ts=base,
            end_ts=base + timedelta(minutes=5),
            duration_s=300,
            status="transcribed",
        )
        db.add(segment)
        db.flush()
        transcript = Transcript(
            segment_id=segment.id,
            final_text="查里斯进房",
            auxiliary_json=json.dumps(
                {
                    "transcript_refinement": {
                        "version": 1,
                        "applied": True,
                        "clean_text": "查里斯进房。",
                        "summary": "进房",
                    }
                }
            ),
        )
        db.add(transcript)
        db.flush()
        transcript_id = transcript.id
        task = SegmentTask(
            segment_id=segment.id,
            session_id=session.id,
            stage=TaskStatus.COMPLETED,
            pipeline_key=f"pipeline:{segment.id}",
        )
        db.add(task)

    result = correct_transcript(transcript_id, "查理斯进房", actor="tester")

    assert result["learned_aliases"] == {"查里斯": "查理斯"}
    assert result["reanalysis"] == {"session_id": result["session_id"], "requested": True}
    completed = process_pending_session_reanalyses()
    assert len(completed) == 1
    with get_session() as db:
        transcript = db.get(Transcript, transcript_id)
        assert transcript is not None
        assert transcript.final_text == "查理斯进房"
        assert transcript.final_text_source == "manual"
        assert transcript.words_json is None
        room = db.get(LiveRoom, room_id)
        config = json.loads(room.room_config_json)
        assert config["aliases"]["查里斯"] == "查理斯"
        assert "查理斯" in config["hotwords"]
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == transcript.segment_id)).one()
        assert task.stage == TaskStatus.QUEUED_FOR_ANALYSIS

    correct_transcript(transcript_id, "查理斯进入直播间", learn_dictionary=False, actor="reviewer")
    row = list_transcripts(session_id=result["session_id"])[0]
    assert (row["raw_text"], row["refined_text"], row["manual_text"]) == (
        "查里斯进房",
        "查里斯进房。",
        "查理斯进入直播间",
    )
    assert [entry["actor"] for entry in row["corrections"]] == ["tester", "reviewer"]
    assert row["scope"] == "full_segment" and row["timing_precision"] == "segment"


def test_reanalysis_without_transcript_returns_segment_to_transcription(temp_db: None) -> None:
    """缺失转写的分段不得被误标成已转写，必须回到 ASR 队列。"""
    base = datetime(2026, 8, 5, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(input_url="missing-transcript", room_id=22)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status="stopped", started_at=base, ended_at=base)
        db.add(session)
        db.flush()
        segment = RawSegment(
            session_id=session.id,
            seq=0,
            file_path="missing.ts",
            start_ts=base,
            end_ts=base + timedelta(minutes=5),
            duration_s=300,
            status="recorded",
        )
        db.add(segment)
        db.flush()
        segment_id = segment.id
        session_id = session.id

    result = queue_session_reanalysis(session_id, reason="model_changed")

    assert result.queued == 1
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == segment_id)).one()
    assert segment is not None and segment.status == "recorded"
    assert task.stage == TaskStatus.QUEUED_FOR_TRANS


def test_derive_aliases_ignores_wholesale_rewrites() -> None:
    """整段改写不应被误学成直播间纠错词。"""
    assert derive_aliases_from_correction("完全不同的一大段旧内容", "另一段毫无关系的新内容") == {}


def test_clean_alias_term_handles_long_untrusted_padding_linearly() -> None:
    """超长用户标点输入应在线性扫描中完成清理。"""
    padding = "_！？— " * 50_000

    assert _clean_alias_term(f"{padding}查理斯{padding}") == "查理斯"
