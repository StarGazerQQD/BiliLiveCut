"""P0 测试: 状态机转换 + 幂等任务创建(V0.1.6)。"""

from __future__ import annotations

import pytest
from sqlmodel import select

from app.db.entities import TaskStatus
from app.pipeline.stage_result import can_transition


class TestStateMachine:
    """合法/非法状态转换。"""

    @pytest.mark.parametrize(
        "src,dst,expected",
        [
            # 正向链路。
            (TaskStatus.RECORDED, TaskStatus.QUEUED_FOR_TRANS, True),
            (TaskStatus.RECORDED, TaskStatus.QUEUED_FOR_ANALYSIS, True),
            (TaskStatus.QUEUED_FOR_TRANS, TaskStatus.TRANSCRIBING, True),
            (TaskStatus.TRANSCRIBING, TaskStatus.QUEUED_FOR_TRANS, True),
            (TaskStatus.TRANSCRIBING, TaskStatus.TRANSCRIBED, True),
            (TaskStatus.TRANSCRIBING, TaskStatus.FAILED, True),
            (TaskStatus.TRANSCRIBING, TaskStatus.TRANSIENT_FAILED, True),
            (TaskStatus.TRANSCRIBED, TaskStatus.QUEUED_FOR_ANALYSIS, True),
            (TaskStatus.QUEUED_FOR_ANALYSIS, TaskStatus.ANALYZING, True),
            (TaskStatus.ANALYZING, TaskStatus.CANDIDATE_CREATED, True),
            (TaskStatus.ANALYZING, TaskStatus.COMPLETED, True),
            (TaskStatus.ANALYZING, TaskStatus.QUEUED_FOR_TRANS, True),
            (TaskStatus.ANALYZING, TaskStatus.FAILED, True),
            (TaskStatus.CANDIDATE_CREATED, TaskStatus.AWAITING_REVIEW, True),
            (TaskStatus.CANDIDATE_CREATED, TaskStatus.REVIEWED_WAITING_ACTION, True),
            (TaskStatus.CANDIDATE_CREATED, TaskStatus.APPROVED, True),
            (TaskStatus.AWAITING_REVIEW, TaskStatus.REVIEWED_WAITING_ACTION, True),
            (TaskStatus.AWAITING_REVIEW, TaskStatus.APPROVED, True),
            (TaskStatus.REVIEWED_WAITING_ACTION, TaskStatus.APPROVED, True),
            (TaskStatus.REVIEWED_WAITING_ACTION, TaskStatus.CANCELLED, True),
            (TaskStatus.APPROVED, TaskStatus.QUEUED_FOR_RENDER, True),
            (TaskStatus.APPROVED, TaskStatus.APPROVED_WAITING_RENDER, True),
            (TaskStatus.APPROVED_WAITING_RENDER, TaskStatus.QUEUED_FOR_RENDER, True),
            (TaskStatus.QUEUED_FOR_RENDER, TaskStatus.RENDERING, True),
            (TaskStatus.RENDERING, TaskStatus.RENDERED, True),
            (TaskStatus.RENDERING, TaskStatus.TRANSIENT_FAILED, True),
            (TaskStatus.RENDERED, TaskStatus.QUEUED_FOR_PUBLISH, True),
            (TaskStatus.RENDERED, TaskStatus.AWAITING_PUBLISH_CONFIRMATION, True),
            (TaskStatus.QUEUED_FOR_PUBLISH, TaskStatus.PUBLISHING, True),
            (TaskStatus.PUBLISHING, TaskStatus.COMPLETED, True),
            (TaskStatus.PUBLISHING, TaskStatus.TRANSIENT_FAILED, True),
            (TaskStatus.AWAITING_REVIEW, TaskStatus.COMPLETED, True),
            (TaskStatus.AWAITING_REVIEW, TaskStatus.CANCELLED, True),
            (TaskStatus.TRANSIENT_FAILED, TaskStatus.QUEUED_FOR_PUBLISH, True),
            (TaskStatus.TRANSIENT_FAILED, TaskStatus.QUEUED_FOR_TRANS, True),
            (TaskStatus.TRANSIENT_FAILED, TaskStatus.TRANSCRIBED, True),
            (TaskStatus.TRANSIENT_FAILED, TaskStatus.FAILED, True),
            # 非法转换。
            (TaskStatus.RECORDED, TaskStatus.TRANSCRIBING, False),
            (TaskStatus.RECORDED, TaskStatus.COMPLETED, False),
            (TaskStatus.AWAITING_REVIEW, TaskStatus.RECORDED, False),
            (TaskStatus.COMPLETED, TaskStatus.QUEUED_FOR_TRANS, False),
            (TaskStatus.FAILED, TaskStatus.PUBLISHING, False),
            (TaskStatus.CANCELLED, TaskStatus.ANALYZING, False),
            (TaskStatus.RENDERING, TaskStatus.AWAITING_REVIEW, False),
            (TaskStatus.REVIEWED_WAITING_ACTION, TaskStatus.QUEUED_FOR_RENDER, False),
            (TaskStatus.APPROVED, TaskStatus.COMPLETED, False),
        ],
    )
    def test_transition(self, src: str, dst: str, expected: bool) -> None:
        """验证所有合法/非法转换。"""
        assert can_transition(src, dst) == expected

    def test_terminal_not_escapable(self) -> None:
        """COMPLETED/FAILED/CANCELLED 不可再转换。"""
        for terminal in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
            for target in (
                TaskStatus.QUEUED_FOR_TRANS,
                TaskStatus.TRANSCRIBING,
                TaskStatus.RENDERING,
            ):
                assert can_transition(terminal, target) is False


def test_analysis_lookahead_waits_for_following_transcript(temp_db: None) -> None:
    """活动直播的当前分段必须等到下一相邻分段转写完成，避免尾部卡在断点。"""
    from datetime import UTC, datetime, timedelta

    from app.db.entities import LiveRoom, RawSegment, RecordingSession, SegmentTask, SessionStatus, Transcript
    from app.db.session import get_session
    from app.pipeline.scheduler import _analysis_lookahead_ready
    from app.pipeline.task_context import update_event_first_context

    base = datetime(2026, 8, 6, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(input_url="lookahead", room_id=188, auto_analyze=True)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status=SessionStatus.RECORDING, started_at=base)
        db.add(session)
        db.flush()
        current = RawSegment(
            session_id=session.id,
            seq=0,
            file_path="0.ts",
            start_ts=base,
            end_ts=base + timedelta(seconds=300),
            duration_s=300,
        )
        following = RawSegment(
            session_id=session.id,
            seq=1,
            file_path="1.ts",
            start_ts=base + timedelta(seconds=300),
            end_ts=base + timedelta(seconds=600),
            duration_s=300,
        )
        db.add(current)
        db.add(following)
        db.flush()
        task = SegmentTask(
            segment_id=current.id,
            session_id=session.id,
            stage=TaskStatus.TRANSCRIBED,
            pipeline_key=f"pipeline:{current.id}",
        )
        db.add(task)
        db.add(Transcript(segment_id=current.id, final_text="当前片段"))
        db.flush()

        assert _analysis_lookahead_ready(db, task) is False
        successor = SegmentTask(
            segment_id=following.id,
            session_id=session.id,
            stage=TaskStatus.QUEUED_FOR_ANALYSIS,
            context_json=update_event_first_context(None, analysis_pass="detect"),
            pipeline_key=f"pipeline:{following.id}",
        )
        db.add(successor)
        db.flush()
        assert _analysis_lookahead_ready(db, task) is False
        successor.stage = TaskStatus.ANALYZING
        db.flush()
        assert _analysis_lookahead_ready(db, task) is False
        db.add(Transcript(segment_id=following.id, final_text="后续片段"))
        db.flush()
        assert _analysis_lookahead_ready(db, task) is True


@pytest.mark.parametrize(
    ("automatic", "following_stage", "expected"),
    [
        (False, None, TaskStatus.QUEUED_FOR_ANALYSIS),
        (False, TaskStatus.RECORDED, TaskStatus.QUEUED_FOR_ANALYSIS),
        (False, TaskStatus.QUEUED_FOR_TRANS, TaskStatus.TRANSCRIBED),
        (True, None, TaskStatus.TRANSCRIBED),
        (True, TaskStatus.RECORDED, TaskStatus.TRANSCRIBED),
    ],
)
def test_explicit_analysis_stops_waiting_only_after_stop_without_future_transcription(
    temp_db: None, automatic: bool, following_stage: str | None, expected: str
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.db.entities import LiveRoom, RawSegment, RecordingSession, SegmentTask, SessionStatus, Transcript
    from app.db.session import get_session
    from app.pipeline.scheduler import advance_recorded, advance_transcribed
    from app.pipeline.stale_recovery import recover_orphans

    start = datetime(2026, 8, 6, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(input_url="manual", room_id=190, auto_analyze=automatic)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status=SessionStatus.RECORDING, started_at=start)
        db.add(session)
        db.flush()
        sid = session.id
        for seq in (0, 1):
            part = RawSegment(
                session_id=sid,
                seq=seq,
                file_path=f"{seq}.ts",
                start_ts=start + timedelta(seconds=10 * seq),
                end_ts=start + timedelta(seconds=10 * (seq + 1)),
                duration_s=10,
            )
            db.add(part)
            db.flush()
            if seq == 0:
                db.add(Transcript(segment_id=part.id, final_text="已转写"))
                task = SegmentTask(
                    segment_id=part.id,
                    session_id=sid,
                    stage=TaskStatus.TRANSCRIBED,
                    context_json='{"reanalysis":{"explicit":true}}',
                )
                db.add(task)
                db.flush()
                task_id = task.id
            elif following_stage == TaskStatus.QUEUED_FOR_TRANS:
                db.add(SegmentTask(segment_id=part.id, session_id=sid, stage=following_stage))
    if following_stage == TaskStatus.RECORDED:
        recover_orphans()
    advance_transcribed()
    with get_session() as db:
        assert db.get_one(SegmentTask, task_id).stage == TaskStatus.TRANSCRIBED
        session = db.get_one(RecordingSession, sid)
        session.status = SessionStatus.STOPPED
        session.ended_at = start + timedelta(seconds=20)
    if not automatic:
        advance_recorded()
    advance_transcribed()
    with get_session() as db:
        assert db.get_one(SegmentTask, task_id).stage == expected
        others = db.exec(select(SegmentTask.stage).where(SegmentTask.id != task_id)).all()
        assert others == ([] if following_stage is None else [following_stage])


def test_analysis_lookahead_releases_final_segment_after_session_stop(temp_db: None) -> None:
    """会话结束后没有下一分段的尾段不能永久停在 transcribed。"""
    from datetime import UTC, datetime, timedelta

    from app.db.entities import LiveRoom, RawSegment, RecordingSession, SegmentTask, SessionStatus
    from app.db.session import get_session
    from app.pipeline.scheduler import _analysis_lookahead_ready

    base = datetime(2026, 8, 6, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(input_url="final-segment", room_id=189)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status=SessionStatus.STOPPED, started_at=base, ended_at=base)
        db.add(session)
        db.flush()
        segment = RawSegment(
            session_id=session.id,
            seq=0,
            file_path="final.ts",
            start_ts=base,
            end_ts=base + timedelta(seconds=300),
            duration_s=300,
        )
        db.add(segment)
        db.flush()
        task = SegmentTask(
            segment_id=segment.id,
            session_id=session.id,
            stage=TaskStatus.TRANSCRIBED,
            pipeline_key=f"pipeline:{segment.id}",
        )
        db.add(task)
        db.flush()

        assert _analysis_lookahead_ready(db, task) is True


class TestEnqueueNext:
    """推进队列:enqueue_next。"""

    def test_valid_transition(self) -> None:
        """合法转换:RECORDED → QUEUED_FOR_TRANS。"""
        from app.db.entities import SegmentTask
        from app.pipeline.stage_result import enqueue_next

        t = SegmentTask(segment_id=1, session_id=1, stage=TaskStatus.RECORDED)
        enqueue_next(t, TaskStatus.QUEUED_FOR_TRANS)
        assert t.stage == TaskStatus.QUEUED_FOR_TRANS
        assert t.attempts == 0

    def test_invalid_transition_raises(self) -> None:
        """非法转换抛出 ValueError。"""
        from app.db.entities import SegmentTask
        from app.pipeline.stage_result import enqueue_next

        t = SegmentTask(segment_id=1, session_id=1, stage=TaskStatus.RECORDED)
        with pytest.raises(ValueError, match="非法"):
            enqueue_next(t, TaskStatus.COMPLETED)


# ════════════════════════════════════════════════════
# V0.1.11-alpha: 重试和 failed_stage
# ════════════════════════════════════════════════════


class TestAttempts:
    """attempts 只在开始执行时增加一次 (V0.1.11-alpha)。"""

    def test_mark_active_increments_once(self) -> None:
        """mark_active 只增一次 attempts。"""
        from app.db.entities import SegmentTask
        from app.pipeline.stage_result import mark_active

        t = SegmentTask(segment_id=1, session_id=1, stage=TaskStatus.TRANSCRIBING)
        assert t.attempts == 0
        mark_active(t)
        assert t.attempts == 1

    def test_enqueue_next_resets_attempts(self) -> None:
        """enqueue_next 重置 attempts 为 0。"""
        from app.db.entities import SegmentTask
        from app.pipeline.stage_result import enqueue_next

        t = SegmentTask(segment_id=1, session_id=1, stage=TaskStatus.RECORDED, attempts=3)
        enqueue_next(t, TaskStatus.QUEUED_FOR_TRANS)
        assert t.attempts == 0


class TestFailedStage:
    """V0.1.11-alpha: failed_stage 精确恢复。"""

    def test_resume_stage_from_transcribing(self) -> None:
        """TRANSCRIBING → QUEUED_FOR_TRANS。"""
        from app.pipeline.stale_recovery import resume_stage

        assert resume_stage(TaskStatus.TRANSCRIBING) == TaskStatus.QUEUED_FOR_TRANS

    def test_resume_stage_from_analyzing(self) -> None:
        """ANALYZING → QUEUED_FOR_ANALYSIS。"""
        from app.pipeline.stale_recovery import resume_stage

        assert resume_stage(TaskStatus.ANALYZING) == TaskStatus.QUEUED_FOR_ANALYSIS

    def test_resume_stage_from_rendering(self) -> None:
        """RENDERING → QUEUED_FOR_RENDER。"""
        from app.pipeline.stale_recovery import resume_stage

        assert resume_stage(TaskStatus.RENDERING) == TaskStatus.QUEUED_FOR_RENDER

    def test_resume_stage_none_defaults_trans(self) -> None:
        """None → QUEUED_FOR_TRANS (安全默认)。"""
        from app.pipeline.stale_recovery import resume_stage

        assert resume_stage(None) == TaskStatus.QUEUED_FOR_TRANS

    def test_mark_failed_records_failed_stage(self) -> None:
        """mark_failed 记录 failed_stage。"""
        from app.db.entities import SegmentTask
        from app.pipeline.stage_result import mark_failed

        t = SegmentTask(segment_id=1, session_id=1, stage=TaskStatus.RENDERING, attempts=1)
        mark_failed(t, "test error", permanent=False)
        assert t.failed_stage == TaskStatus.RENDERING
        assert t.stage == TaskStatus.TRANSIENT_FAILED


class TestRetry:
    """V0.1.11-alpha: 重试恢复逻辑。"""

    @pytest.mark.parametrize(
        ("failed_stage", "expected"),
        [
            (TaskStatus.TRANSCRIBING, TaskStatus.QUEUED_FOR_TRANS),
            (TaskStatus.ANALYZING, TaskStatus.QUEUED_FOR_ANALYSIS),
        ],
    )
    def test_retry_persists_queue_for_failed_stage(self, temp_db: None, failed_stage: str, expected: str) -> None:
        from app.db.entities import SegmentTask
        from app.db.session import get_session
        from app.pipeline.stage_result import make_stage_key
        from app.pipeline.task_worker import retry_task

        with get_session() as db:
            task = SegmentTask(
                segment_id=1,
                session_id=1,
                stage=TaskStatus.TRANSIENT_FAILED,
                failed_stage=failed_stage,
                attempts=3,
                last_error="timeout",
            )
            db.add(task)
            db.flush()
            task_id = task.id
        assert task_id is not None
        assert retry_task(task_id)
        assert not retry_task(task_id)
        with get_session() as db:
            queued = db.get(SegmentTask, task_id)
            assert queued is not None
            assert queued.stage == expected
            assert queued.stage_key == make_stage_key(1, expected)
            assert queued.attempts == 0
            assert queued.last_error is None


def test_recover_orphans_handles_existing_task_ids(temp_db: None) -> None:
    """历史任务多于 SQLite 参数上限时仍能幂等恢复。"""
    import sqlite3

    from sqlalchemy import event

    from app.db.entities import RawSegment, SegmentStatus, SegmentTask
    from app.db.session import engine, get_session
    from app.pipeline.stale_recovery import recover_orphans

    with get_session() as db:
        db.add_all(
            [
                RawSegment(id=4101, session_id=5101, seq=0, file_path="existing.ts", status=SegmentStatus.RECORDED),
                RawSegment(id=4102, session_id=5101, seq=1, file_path="orphan.ts", status=SegmentStatus.RECORDED),
                SegmentTask(segment_id=4101, session_id=5101, stage=TaskStatus.RECORDED),
            ]
        )

        for index in range(80):
            db.add(RawSegment(id=4200 + index, session_id=5101, seq=index + 2, file_path=f"{index}.ts"))
            db.add(SegmentTask(segment_id=4200 + index, session_id=5101, stage=TaskStatus.RECORDED))

    limits: dict[sqlite3.Connection, int] = {}

    def restrict(conn: sqlite3.Connection, *_args: object) -> None:
        limits[conn] = conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 64)

    def release(conn: sqlite3.Connection, *_args: object) -> None:
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limits.pop(conn))

    event.listen(engine, "checkout", restrict)
    event.listen(engine, "checkin", release)
    try:
        recover_orphans()
        recover_orphans()
    finally:
        event.remove(engine, "checkout", restrict)
        event.remove(engine, "checkin", release)

    with get_session() as db:
        tasks = db.exec(select(SegmentTask).order_by(SegmentTask.segment_id)).all()
        assert [task.segment_id for task in tasks] == [4101, 4102, *range(4200, 4280)]


# ════════════════════════════════════════════════════
# V0.1.11-alpha: 模型一致性
# ════════════════════════════════════════════════════


class TestDataModelConsistency:
    """V0.1.11-alpha: 数据模型语义校验。"""

    def test_highlight_topic_has_confirmed_by_user(self) -> None:
        """HighlightTopic 有 confirmed_by_user 字段。"""
        from app.db.entities import HighlightTopic

        assert hasattr(HighlightTopic, "confirmed_by_user")

    def test_segment_task_has_failed_stage(self) -> None:
        """SegmentTask 有 failed_stage 字段。"""
        from app.db.entities import SegmentTask

        assert hasattr(SegmentTask, "failed_stage")

    def test_segment_task_has_heartbeat_at(self) -> None:
        """SegmentTask 有 heartbeat_at 字段。"""
        from app.db.entities import SegmentTask

        assert hasattr(SegmentTask, "heartbeat_at")

    def test_segment_task_has_event_id(self) -> None:
        """SegmentTask 有 event_id 字段。"""
        from app.db.entities import SegmentTask

        assert hasattr(SegmentTask, "event_id")

    def test_task_status_has_stale(self) -> None:
        """TaskStatus 有 STALE 状态。"""
        from app.db.entities import TaskStatus

        assert hasattr(TaskStatus, "STALE")


def test_resolve_event_id_returns_existing_event(temp_db: None) -> None:
    """_resolve_event_id:找到已有 Event 时返回其 ID (不创建新)。"""
    import datetime

    from app.db.entities import HighlightCandidate, HighlightEvent, ReviewStatus
    from app.db.session import get_session

    with get_session() as db:
        cand = HighlightCandidate(
            session_id=1,
            peak_ts=datetime.datetime(2025, 1, 1, 12, 0),
            start_ts=datetime.datetime(2025, 1, 1, 11, 59),
            end_ts=datetime.datetime(2025, 1, 1, 12, 1),
            highlight_score=0.75,
            dedup_hash="resolve-existing-event",
        )
        db.add(cand)
        db.flush()
        event = HighlightEvent(
            candidate_id=cand.id,
            session_id=1,
            review_status=ReviewStatus.APPROVED_SOLO,
            review_by="manual",
        )
        db.add(event)
        db.flush()
        db.refresh(event)

    from app.clipping.core import _resolve_event_id

    with get_session() as db:
        resolved = _resolve_event_id(db, cand.id)
    assert resolved == event.id
