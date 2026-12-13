"""录制停止状态、人工暂停和直播打点测试。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.plugins.live_source import SourceRoom, StreamSpec
from app.sources.bilibili.client import RoomInfo
from tests.source_fixtures import bind_bilibili_room

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


@pytest.mark.parametrize("transport", ["hls", "flv"])
def test_recording_http_persistence_is_scoped_to_hls(tmp_path: Path, transport: str) -> None:
    from app.recording.recorder import Recorder

    recorder = Recorder(SourceRoom(platform="bilibili", source_id="1", canonical_url="https://live.bilibili.com/1"), 1)
    command = recorder._build_ffmpeg_cmd(
        StreamSpec(
            url="https://cdn.example/live", transport=transport, container="ts" if transport == "hls" else "flv"
        ),
        tmp_path,
        "test",
        tmp_path / "segments.csv",
    )
    if transport == "hls":
        index = command.index("-http_persistent")
        assert command[index + 1] == "0" and index < command.index("-i")
    else:
        assert "-http_persistent" not in command


def test_recording_summary_keeps_fatal_tail_and_redacts_credentials() -> None:
    from loguru import logger

    from app.core.ffmpeg_errors import FfmpegErrorType
    from app.recording.recorder import Recorder, _ReconnectBudget

    recorder = Recorder(SourceRoom(platform="bilibili", source_id="1", canonical_url="https://live.bilibili.com/1"), 1)
    recorder._stderr_tail = [
        "[tcp @ x] connection timed out " * 40,
        "Assertion v->input failed at libavformat/hls.c:1907 https://cdn.example/live?token=secret",
    ]
    recorder._diagnostic_secrets = ["secret"]
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        recorder._log_recording_exit(3221226505, FfmpegErrorType.PROCESS_CRASH, _ReconnectBudget(), True, 1)
    finally:
        logger.remove(sink)
    assert len(messages) == 1 and "Assertion v->input failed" in messages[0]
    assert "category=PROCESS_CRASH" in messages[0] and "secret" not in messages[0]


@pytest.fixture(autouse=True)
def _isolate_notifications() -> Iterator[None]:
    """避免人工打点通知泄漏到其他测试。"""
    from app.web.services import notifications

    notifications._NOTIFICATIONS.clear()  # noqa: SLF001
    yield
    notifications._NOTIFICATIONS.clear()  # noqa: SLF001


class _FakeRecorder:
    """供 RecorderManager 生命周期测试使用的最小录制器。"""

    def __init__(self, session_id: int) -> None:
        self.session_id = session_id
        self.stop_event = asyncio.Event()
        self.force_called = False
        self.failures: list[str] = []
        self.stop_requested = False
        self.recording_error: str | None = None
        self.intent_generation: str | None = None
        self.source_room = SourceRoom(
            platform="bilibili", source_id="200", canonical_url="https://live.bilibili.com/200"
        )

    def stop(self) -> None:
        self.stop_requested = True
        self.stop_event.set()

    def force_stop(self) -> None:
        self.stop_requested = True
        self.force_called = True
        self.stop_event.set()

    def fail(self, message: str) -> None:
        self.failures.append(message)

    async def run(self) -> None:
        await self.stop_event.wait()


@pytest.mark.asyncio
async def test_start_uses_pipeline_default_and_enables_room_analysis(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    """Web 默认 Pipeline 开启时必须同步 auto_analyze，否则片段回调会被跳过。"""
    from app.db.entities import LiveRoom
    from app.db.session import get_session
    from app.web.services import rooms

    with get_session() as db:
        room = LiveRoom(input_url="pipeline-default", room_id=202, authorized=True, auto_analyze=False)
        db.add(room)
        db.flush()
        bind_bilibili_room(db, room)
        room_id = room.id
    assert room_id is not None

    callback_args: dict[str, object] = {}
    metadata_requests: list[tuple[str, bool]] = []

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get_room_info(self, room_ref: str, *, include_detail: bool) -> RoomInfo:
            metadata_requests.append((room_ref, include_detail))
            return RoomInfo(
                room_id=202,
                short_id=0,
                uid=0,
                title="开录前最新标题",
                live_status=1,
                uploader_name="最新主播名",
            )

    def fake_callback(**kwargs: object) -> object:
        callback_args.update(kwargs)
        return object()

    class StartRecorder(_FakeRecorder):
        def __init__(self, **_kwargs: object) -> None:
            super().__init__(session_id=77)

    monkeypatch.setattr(rooms.settings_store, "recording_pipeline_enabled", lambda: True)
    monkeypatch.setattr("app.pipeline.orchestrator.make_pipeline_callback", fake_callback)
    monkeypatch.setattr(rooms, "Recorder", StartRecorder)
    monkeypatch.setattr("app.sources.bilibili.source.BilibiliLiveClient", lambda **_kwargs: FakeClient())
    monkeypatch.setattr("app.sources.bilibili.source.get_bilibili_cookie", lambda: "")

    manager = rooms.RecorderManager()
    await manager.start(room_id, pipeline=None, produce=False)
    try:
        with get_session() as db:
            updated = db.get(LiveRoom, room_id)
            assert updated is not None
            assert updated.auto_analyze is True
            assert updated.title == "开录前最新标题"
            assert updated.uploader_name == "最新主播名"
        assert manager.status(room_id)["pipeline_enabled"] is True
        assert callback_args == {"produce": False, "room_id": room_id}
        assert metadata_requests == [("202", True)]
    finally:
        await manager.stop(room_id, mode="force")


@pytest.mark.asyncio
async def test_metadata_refresh_failure_preserves_cached_room_info(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    """开录前资料查询失败时保留缓存标题，不得破坏房间配置。"""
    from app.db.entities import LiveRoom
    from app.db.session import get_session
    from app.web.services import rooms

    with get_session() as db:
        room = LiveRoom(
            input_url="metadata-fallback",
            room_id=303,
            authorized=True,
            title="缓存标题",
            uploader_name="缓存主播",
        )
        db.add(room)
        db.flush()
        bind_bilibili_room(db, room)
        room_id = room.id
    assert room_id is not None

    class FailingClient:
        async def __aenter__(self) -> FailingClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get_room_info(self, _room_ref: str, *, include_detail: bool) -> object:
            assert include_detail is True
            raise RuntimeError("metadata unavailable")

    monkeypatch.setattr("app.sources.bilibili.source.BilibiliLiveClient", lambda **_kwargs: FailingClient())
    monkeypatch.setattr("app.sources.bilibili.source.get_bilibili_cookie", lambda: "")

    await rooms.refresh_room_metadata(room_id)  # noqa: SLF001

    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        assert room is not None
        assert room.title == "缓存标题"
        assert room.uploader_name == "缓存主播"


def _seed_room_session(tmp_path: Path) -> tuple[int, int, datetime]:
    """创建房间和活动会话。"""
    from app.db.entities import LiveRoom, RecordingSession, SessionStatus
    from app.db.session import get_session

    now = datetime.now(UTC).replace(microsecond=0)
    with get_session() as db:
        room = LiveRoom(input_url="control", room_id=200, authorized=True, auto_record=True, enabled=True)
        db.add(room)
        db.flush()
        bind_bilibili_room(db, room)
        session = RecordingSession(
            room_id=room.id,
            status=SessionStatus.RECORDING,
            started_at=now - timedelta(seconds=30),
        )
        db.add(session)
        db.flush()
        room_id = room.id
        session_id = session.id
    assert room_id is not None
    assert session_id is not None
    return room_id, session_id, now


def test_dashboard_uses_shared_recording_runtime(temp_db: None) -> None:
    """仪表盘必须读取录制控制 API 使用的同一份运行时状态。"""
    from app.db.entities import LiveRoom, SessionStatus
    from app.db.session import get_session
    from app.web.services import dashboard as dashboard_service
    from app.web.services.rooms import recorder_manager

    with get_session() as db:
        room = LiveRoom(input_url="dashboard-runtime", room_id=201, authorized=True)
        db.add(room)
        db.flush()
        bind_bilibili_room(db, room)
        room_id = room.id
    assert room_id is not None

    recorder_manager._set_state(room_id, SessionStatus.RECORDING, session_id=42)  # noqa: SLF001
    try:
        payload = dashboard_service.dashboard_state()
        room_payload = next(item for item in payload["rooms"] if item["id"] == room_id)
        assert room_payload["running"] is False
        assert room_payload["recording_state"] == SessionStatus.RECORDING
        assert room_payload["active_session_id"] == 42
    finally:
        recorder_manager._runtime.pop(room_id, None)  # noqa: SLF001


@pytest.mark.asyncio
async def test_graceful_stop_persists_pause_and_cancels_pending(
    temp_db: None,
    tmp_path: Path,
) -> None:
    """人工停止完成收尾、暂停自动拉起并按需取消下游任务。"""
    from sqlmodel import select

    from app.analysis.room_config import load_room_config
    from app.db.entities import LiveRoom, RawSegment, RecordingSession, SegmentTask, SessionStatus, TaskStatus
    from app.db.session import get_session
    from app.web.services.rooms import RecorderManager

    room_id, session_id, now = _seed_room_session(tmp_path)
    media_path = tmp_path / "segment.ts"
    media_path.touch()
    with get_session() as db:
        segment = RawSegment(
            session_id=session_id,
            seq=0,
            file_path=str(media_path),
            start_ts=now - timedelta(seconds=20),
            end_ts=now,
            duration_s=20,
        )
        db.add(segment)
        db.flush()
        db.add(
            SegmentTask(
                segment_id=segment.id,
                session_id=session_id,
                stage=TaskStatus.QUEUED_FOR_TRANS,
                pipeline_key=f"pipeline:{segment.id}",
            )
        )

    manager = RecorderManager()
    recorder = _FakeRecorder(session_id)
    manager._recorders[room_id] = recorder  # type: ignore[assignment]  # noqa: SLF001
    manager._tasks[room_id] = asyncio.create_task(recorder.run())  # noqa: SLF001

    result = await manager.stop(
        room_id,
        mode="graceful",
        pause_auto_restart=True,
        mark_paused=True,
        cancel_pending=True,
    )

    assert result == {
        "state": SessionStatus.PAUSED,
        "session_id": session_id,
        "forced": False,
        "cancelled_tasks": 1,
    }
    assert manager.status(room_id)["state"] == SessionStatus.PAUSED
    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        session = db.get(RecordingSession, session_id)
        task = db.exec(select(SegmentTask).where(SegmentTask.session_id == session_id)).one()
        assert load_room_config(room)["recording_paused"] is True
        assert session.status == SessionStatus.PAUSED
        assert task.stage == TaskStatus.CANCELLED


@pytest.mark.asyncio
async def test_manual_stop_suppresses_restart_without_showing_paused(temp_db: None, tmp_path: Path) -> None:
    """“停止并收尾”阻止监控器重启，但会话与界面均应显示已停止。"""
    from app.analysis.room_config import load_room_config
    from app.db.entities import LiveRoom, RecordingSession, SessionStatus
    from app.db.session import get_session
    from app.web.services.rooms import RecorderManager

    room_id, session_id, _ = _seed_room_session(tmp_path)
    manager = RecorderManager()
    recorder = _FakeRecorder(session_id)
    manager._recorders[room_id] = recorder  # type: ignore[assignment]  # noqa: SLF001
    manager._tasks[room_id] = asyncio.create_task(recorder.run())  # noqa: SLF001

    result = await manager.stop(
        room_id,
        mode="graceful",
        pause_auto_restart=True,
        mark_paused=False,
    )

    assert result["state"] == SessionStatus.STOPPED
    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        session = db.get(RecordingSession, session_id)
        room_config = load_room_config(room)
        assert room_config["recording_paused"] is False
        assert room_config["recording_auto_restart_suppressed"] is True
        assert session.status == SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_force_stop_reports_forced_state(temp_db: None, tmp_path: Path) -> None:
    """强制停止会立即终止录制器并返回明确状态。"""
    from app.web.services.rooms import RecorderManager

    room_id, session_id, _ = _seed_room_session(tmp_path)
    manager = RecorderManager()
    recorder = _FakeRecorder(session_id)
    manager._recorders[room_id] = recorder  # type: ignore[assignment]  # noqa: SLF001
    manager._tasks[room_id] = asyncio.create_task(recorder.run())  # noqa: SLF001

    result = await manager.stop(room_id, mode="force")

    assert recorder.force_called is True
    assert result["forced"] is True
    assert result["state"] == "force_stopped"


@pytest.mark.asyncio
async def test_paused_stopping_session_is_not_auto_recovered(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """进程在人工停止期间退出时,重启不会把房间再次拉起。"""
    from app.analysis.room_config import merge_room_config
    from app.db.entities import LiveRoom, RecordingSession, SessionStatus
    from app.db.session import get_session
    from app.web.services import rooms

    room_id, session_id, _ = _seed_room_session(tmp_path)
    from app.recording import intents
    from app.recording.writer_ownership import SessionWriter
    from app.sources.rooms import room_source

    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        room.room_config_json = json.dumps(merge_room_config(room, {"recording_paused": True}), ensure_ascii=False)
        session = db.get(RecordingSession, session_id)
        session.status = SessionStatus.STOPPING
        db.add(room)
        db.add(session)
        with SessionWriter.create(tmp_path / "writers") as writer:
            intent = intents.accept(db, room_id, room_source(room, db), pipeline=False, produce=False, origin="manual")
            intents.bind_session(db, session_id, room_id, intent.generation, writer.identity)
            intents.stop_intent(db, room_id, "用户暂停录制")

    async def unexpected_start(*args: object, **kwargs: object) -> None:
        raise AssertionError("人工暂停房间不应自动恢复")

    monkeypatch.setattr(rooms.recorder_manager, "start", unexpected_start)
    await rooms.settle_interrupted_recordings()
    recovered = await rooms.auto_recover_interrupted_sessions()

    assert recovered == []
    with get_session() as db:
        assert db.get(RecordingSession, session_id).status == SessionStatus.PAUSED


@pytest.mark.asyncio
async def test_manual_marker_is_persisted_and_clamped_to_media(temp_db: None, tmp_path: Path) -> None:
    """直播打点生成待审候选,会话结束时按真实媒体终点收敛。"""
    from sqlmodel import select

    from app.db.entities import HighlightCandidate, HighlightEvent, RawSegment
    from app.db.session import get_session
    from app.web.services.rooms import RecorderManager, _finalize_manual_markers

    room_id, session_id, now = _seed_room_session(tmp_path)
    manager = RecorderManager()
    recorder = _FakeRecorder(session_id)
    manager._recorders[room_id] = recorder  # type: ignore[assignment]  # noqa: SLF001
    manager._tasks[room_id] = asyncio.create_task(recorder.run())  # noqa: SLF001

    marker = manager.mark_highlight(
        room_id,
        pre_roll_s=20,
        post_roll_s=40,
        note="五杀",
    )
    with get_session() as db:
        candidate = db.get(HighlightCandidate, marker["candidate_id"])
        event = db.get(HighlightEvent, marker["event_id"])
        assert candidate.reason == "人工打点: 五杀"
        assert event.review_by == "manual_marker"
        metadata = json.loads(candidate.features_json)
        assert metadata["state"] == "waiting_for_media"

        media_path = tmp_path / "manual-marker.ts"
        media_path.touch()
        db.add(
            RawSegment(
                session_id=session_id,
                seq=0,
                file_path=str(media_path),
                start_ts=now - timedelta(seconds=30),
                end_ts=now + timedelta(seconds=5),
                duration_s=35,
            )
        )

    _finalize_manual_markers(session_id)
    with get_session() as db:
        candidate = db.get(HighlightCandidate, marker["candidate_id"])
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).one()
        assert candidate.end_ts == (now + timedelta(seconds=5)).replace(tzinfo=None)
        assert event.adjusted_end_ts == candidate.end_ts
        assert json.loads(candidate.features_json)["state"] == "ready"

    recorder.stop()
    await manager._tasks[room_id]  # noqa: SLF001


@pytest.mark.parametrize("action", ["kill", "terminate", "stdin"])
async def test_stop_signal_racing_process_exit(action: str) -> None:
    from app.recording.recorder import Recorder
    from tests.process_fixtures import ExternalProcess

    class Exiting(ExternalProcess):
        def kill(self) -> None:
            self.returncode = 0
            raise ProcessLookupError()

        def terminate(self) -> None:
            self.returncode = 0
            raise PermissionError()

        def write(self, _data: bytes) -> None:
            self.returncode = 0
            raise OSError("pipe unavailable")

    recorder = Recorder(
        source_room=SourceRoom(platform="bilibili", source_id="1", canonical_url="https://live.bilibili.com/1"),
        db_room_id=1,
    )
    proc = Exiting()
    if action == "stdin":
        proc.stdin = proc
    recorder._active_process = proc
    if action == "kill":
        recorder.force_stop()
    else:
        recorder.stop()
        await recorder._terminate_on_stop(proc)
    assert proc.returncode == 0
    assert not recorder._recording_error


def test_recorder_force_stop_kills_active_process(monkeypatch: MonkeyPatch) -> None:
    """Recorder 强制停止会终止活动 FFmpeg 进程。"""
    from app.recording.recorder import Recorder

    class _Process:
        returncode = None

        def __init__(self) -> None:
            self.killed = False

        def kill(self) -> None:
            self.killed = True

    recorder = Recorder(
        source_room=SourceRoom(platform="bilibili", source_id="1", canonical_url="https://live.bilibili.com/1"),
        db_room_id=1,
    )
    process = _Process()
    recorder._active_process = process  # type: ignore[assignment]  # noqa: SLF001
    monkeypatch.setattr(recorder, "_update_session", lambda **kwargs: None)

    recorder.force_stop()

    assert process.killed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cookie", ["", "SESSDATA=valid; DedeUserID=456"])
async def test_recorder_passes_cookie_to_fallback_capable_danmaku_client(
    temp_db: None,
    monkeypatch: MonkeyPatch,
    cookie: str,
) -> None:
    """录制器应传入当前 Cookie；无 Cookie 时仍必须启动匿名采集。"""
    from app.recording import recorder as recorder_module
    from app.sources.bilibili import danmaku as danmaku_module

    created: list[tuple[int, int, str]] = []

    class _FallbackDanmakuClient:
        def __init__(self, room_id: int, session_id: int, cookie: str, **kwargs: object) -> None:
            created.append((room_id, session_id, cookie))

        async def run(self) -> None:
            return

        def stop(self) -> None:
            return

    monkeypatch.setattr(recorder_module.settings, "collect_danmaku", True)
    monkeypatch.setattr("app.sources.bilibili.source.get_bilibili_cookie", lambda: cookie)
    monkeypatch.setattr(danmaku_module, "DanmakuClient", _FallbackDanmakuClient)

    recorder = recorder_module.Recorder(
        source_room=SourceRoom(
            platform="bilibili", source_id="856077", canonical_url="https://live.bilibili.com/856077"
        ),
        db_room_id=1,
    )
    from app.sources.bilibili.source import BilibiliSource

    recorder._source = BilibiliSource()
    recorder._session_id = 9  # noqa: SLF001
    await recorder._start_danmaku()  # noqa: SLF001
    await asyncio.sleep(0)

    assert created == [(856077, 9, cookie)]
    assert recorder._danmaku is not None  # noqa: SLF001
    await recorder._stop_danmaku()  # noqa: SLF001


def test_reconnect_budget_honors_count_time_and_reset() -> None:
    """连续重试预算应按次数或时长耗尽，并在成功后完全归零。"""
    from app.recording.recorder import _ReconnectBudget

    budget = _ReconnectBudget()
    budget.record_failure(10.0)
    assert budget.exhaustion_reason(20.0, max_attempts=2, max_elapsed_s=30) is None

    budget.record_failure(20.0)
    assert "2/2 次" in (budget.exhaustion_reason(20.0, max_attempts=2, max_elapsed_s=30) or "")

    budget.reset()
    budget.begin(100.0)
    assert budget.exhaustion_reason(129.9, max_attempts=0, max_elapsed_s=30) is None
    assert "30.0/30 秒" in (budget.exhaustion_reason(130.0, max_attempts=0, max_elapsed_s=30) or "")


@pytest.mark.parametrize("db_room_id", [3, 5])
async def test_transport_eof_refreshes_signed_address_and_stops_at_budget(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch, db_room_id: int
) -> None:
    from app.db.entities import AppSetting, LiveRoom, RecordingSession, SessionStatus
    from app.db.session import get_session
    from app.pipeline import storage_lifecycle
    from app.recording import recorder as recorder_module

    source_room = SourceRoom(
        platform="bilibili",
        source_id=str(100000 + db_room_id),
        canonical_url=f"https://live.bilibili.com/{100000 + db_room_id}",
    )
    with get_session() as db:
        room = LiveRoom(
            id=db_room_id, room_id=int(source_room.source_id), platform="bilibili", input_url=source_room.canonical_url
        )
        db.add(room)
        db.flush()
        bind_bilibili_room(db, room)
    requested: list[str] = []
    launched: list[str] = []

    async def fresh_stream(self: object, room: SourceRoom, preference: object) -> list[StreamSpec]:
        assert room == source_room
        url = f"https://cdn.example.com/stream.m3u8?token=private-{db_room_id}-{len(requested)}"
        requested.append(url)
        return [StreamSpec(url=url, transport="hls", container="ts", quality_id="250")]

    original_spawn = asyncio.create_subprocess_exec
    fake_ffmpeg = tmp_path / "ffmpeg_eof.py"
    fake_ffmpeg.write_text(
        "import sys; print('[https @ 000001] End of file',file=sys.stderr,flush=True);sys.exit(1)", encoding="utf-8"
    )

    async def spawn(*args: str, **kwargs: object) -> asyncio.subprocess.Process:
        launched.append(args[args.index("-i") + 1])
        if os.name != "nt":
            # 仅替换外部 FFmpeg 命令，保留真实监管器及其启动握手。
            return await original_spawn(*args[:7], sys.executable, sys.executable, str(fake_ffmpeg), **kwargs)
        return await original_spawn(sys.executable, str(fake_ffmpeg), **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(storage_lifecycle, "should_stop_recording", lambda: False)
    monkeypatch.setattr(recorder_module.settings, "collect_danmaku", False)
    monkeypatch.setattr(recorder_module.settings, "recording_reconnect_max_attempts", 2)
    monkeypatch.setattr(recorder_module.settings, "recording_reconnect_max_elapsed_s", 0)
    monkeypatch.setattr("app.sources.bilibili.source.BilibiliSource.get_streams", fresh_stream)
    recorder = recorder_module.Recorder(source_room=source_room, db_room_id=db_room_id, metadata_prepared=True)
    await recorder.run()
    assert len(requested) == 2 and len(set(requested)) == 2
    assert launched == requested
    assert recorder.retry_budget_exhausted and recorder._active_process is None
    with get_session() as db:
        session = db.get(RecordingSession, recorder.session_id)
        assert session is not None and session.status == SessionStatus.ERROR
        assert session.reconnect_count == 1
        selection = db.get(AppSetting, f"session_stream:{recorder.session_id}")
        assert selection is not None
        assert json.loads(selection.value)["quality_id"] == "250"
        assert "private-" not in selection.value and "cdn.example.com" not in selection.value


async def test_temporary_stream_failure_budget_keeps_error_status(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.db.entities import RecordingSession
    from app.db.session import get_session
    from app.plugins.live_source import SourceTemporaryError
    from app.recording import recorder as recorder_module

    room_id, _, _ = _seed_room_session(tmp_path)
    recorder = recorder_module.Recorder(
        source_room=SourceRoom(platform="bilibili", source_id="200", canonical_url="https://live.bilibili.com/200"),
        db_room_id=room_id,
        metadata_prepared=True,
    )

    async def failed_stream(room: SourceRoom, preference: object) -> list[StreamSpec]:
        raise SourceTemporaryError("live but no compatible quality")

    monkeypatch.setattr(recorder_module.source_registry, "get_streams", failed_stream)
    monkeypatch.setattr(recorder_module.settings, "collect_danmaku", False)
    monkeypatch.setattr(recorder_module.settings, "recording_reconnect_max_attempts", 2)
    monkeypatch.setattr(recorder_module.settings, "reconnect_max_backoff_s", 0.01)
    await recorder.run()
    with get_session() as db:
        session = db.get(RecordingSession, recorder.session_id)
        assert session.status == "error"
        assert "取流暂时失败" in session.error_message


@pytest.mark.asyncio
async def test_recorder_auto_stops_after_consecutive_retry_limit(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """持续无流达到次数上限后按真实失败收尾。"""
    from app.db.entities import RecordingSession
    from app.db.session import get_session
    from app.pipeline import storage_lifecycle
    from app.recording import recorder as recorder_module

    room_id, _, _ = _seed_room_session(tmp_path)
    states: list[str] = []

    def on_state(status: str, session_id: int | None) -> None:
        states.append(status)

    recorder = recorder_module.Recorder(
        source_room=SourceRoom(platform="bilibili", source_id="200", canonical_url="https://live.bilibili.com/200"),
        db_room_id=room_id,
        metadata_prepared=True,
        on_state=on_state,
    )
    fetch_calls = 0

    async def fetch_stream(_self: object, _room: SourceRoom, _preference: object) -> list[StreamSpec]:
        nonlocal fetch_calls
        fetch_calls += 1
        return []

    monkeypatch.setattr(storage_lifecycle, "should_stop_recording", lambda: False)
    monkeypatch.setattr(recorder_module.settings, "collect_danmaku", False)
    monkeypatch.setattr(recorder_module.settings, "recording_reconnect_max_attempts", 3)
    monkeypatch.setattr(recorder_module.settings, "recording_reconnect_max_elapsed_s", 0)
    monkeypatch.setattr("app.sources.bilibili.source.BilibiliSource.get_streams", fetch_stream)
    monkeypatch.setattr(recorder_module.settings, "reconnect_max_backoff_s", 0.01)

    await recorder.run()

    assert fetch_calls == 3
    with get_session() as db:
        assert "3/3 次" in db.get(RecordingSession, recorder.session_id).error_message
    assert states[-2:] == ["finalizing", "error"]


@pytest.mark.asyncio
async def test_recorder_resets_retry_limit_after_productive_reconnect(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """重连后产出片段应清零旧失败，下一次断流获得完整重试预算。"""
    from app.pipeline import storage_lifecycle
    from app.recording import recorder as recorder_module

    room_id, session_id, _ = _seed_room_session(tmp_path)
    recorder = recorder_module.Recorder(
        source_room=SourceRoom(
            platform="bilibili", source_id="23771139", canonical_url="https://live.bilibili.com/23771139"
        ),
        db_room_id=room_id,
    )
    stream = StreamSpec(url="https://example.invalid/live.m3u8", transport="hls", container="ts", quality_id="10000")
    streams: list[object | None] = [None, stream, None, None]
    updates: list[dict[str, object]] = []

    def create_session() -> int:
        return session_id

    def update_session(**kwargs: object) -> None:
        updates.append(kwargs)

    async def fetch_stream(_self: object, _room: SourceRoom, _preference: object) -> list[StreamSpec]:
        item = streams.pop(0)
        return [item] if item else []

    async def record_once(_stream: object, _out_dir: Path) -> int:
        (_out_dir / "productive.ts").write_bytes(b"segment-registration-fixture")
        await recorder._register_segment(f"productive.ts,0,{recorder_module.settings.segment_duration_s}", _out_dir)
        return 1

    async def no_wait(_seconds: float) -> None:
        await asyncio.sleep(0)

    def increment_reconnect() -> None:
        return None

    monkeypatch.setattr(recorder_module, "session_raw_dir", lambda _session_id: tmp_path)
    monkeypatch.setattr(storage_lifecycle, "should_stop_recording", lambda: False)
    monkeypatch.setattr(recorder_module.settings, "collect_danmaku", False)
    monkeypatch.setattr(recorder_module.settings, "recording_reconnect_max_attempts", 2)
    monkeypatch.setattr(recorder_module.settings, "recording_reconnect_max_elapsed_s", 0)
    monkeypatch.setattr(recorder, "_create_session", create_session)
    monkeypatch.setattr(recorder, "_update_session", update_session)
    monkeypatch.setattr("app.sources.bilibili.source.BilibiliSource.get_streams", fetch_stream)
    monkeypatch.setattr(recorder, "_record_once", record_once)
    monkeypatch.setattr(recorder, "_increment_reconnect", increment_reconnect)
    monkeypatch.setattr(recorder, "_sleep_or_stop", no_wait)

    await recorder.run()

    assert streams == []
    assert any("2/2 次" in str(update.get("error_message", "")) for update in updates)


@pytest.mark.asyncio
async def test_manager_cleans_up_naturally_finished_recorder(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """录制器自行结束后应移除运行任务、关闭房间标记并恢复网感采集。"""
    from app.db.entities import LiveRoom
    from app.db.session import get_session
    from app.trends.scheduler import trend_scheduler
    from app.web.services.rooms import RecorderManager

    room_id, session_id, _ = _seed_room_session(tmp_path)
    recorder = _FakeRecorder(session_id)
    recorder.stop_event.set()
    resumed: list[bool] = []

    def resume_after_recording() -> None:
        resumed.append(True)

    monkeypatch.setattr(trend_scheduler, "resume_after_recording", resume_after_recording)
    manager = RecorderManager()
    manager._recorders[room_id] = recorder  # type: ignore[assignment]  # noqa: SLF001
    task = asyncio.create_task(manager._run_recorder(room_id, recorder))  # type: ignore[arg-type]  # noqa: SLF001
    manager._tasks[room_id] = task  # noqa: SLF001

    await task

    assert room_id not in manager._recorders  # noqa: SLF001
    assert room_id not in manager._tasks  # noqa: SLF001
    assert resumed == [True]
    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        assert room is not None
        assert room.enabled is False


@pytest.mark.asyncio
async def test_legacy_retry_hold_still_waits_for_a_real_offline_transition(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    bili_live_feed,
) -> None:
    """新故障进入冷却，已有等待下播标记仍只由真实离线解除。"""
    from app.analysis.room_config import load_room_config, merge_room_config
    from app.db.entities import LiveRoom
    from app.db.session import get_session
    from app.pipeline import live_monitor as live_monitor_module
    from app.web.services import rooms as rooms_service
    from app.web.services.rooms import RecorderManager

    room_id, session_id, _ = _seed_room_session(tmp_path)
    recorder = _FakeRecorder(session_id)
    recorder.retry_budget_exhausted = True
    recorder.stop_event.set()
    manager = RecorderManager()
    task = asyncio.create_task(manager._run_recorder(room_id, recorder))  # type: ignore[arg-type]  # noqa: SLF001
    manager._tasks[room_id] = task  # noqa: SLF001
    manager._recorders[room_id] = recorder  # type: ignore[assignment]  # noqa: SLF001
    await task

    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        assert room is not None
        assert load_room_config(room)["recording_wait_for_next_live"] is False
        assert manager.recovery(room_id) is not None
        room.auto_record = True
        room.enabled = True
        room.room_config_json = json.dumps(
            merge_room_config(room, {"recording_wait_for_next_live": True}),
            ensure_ascii=False,
        )
        db.add(room)

    live_state = {"value": 1}

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get_room_info(self, _room_id: str, *, include_detail: bool) -> RoomInfo:
            assert isinstance(include_detail, bool)
            return RoomInfo(
                room_id=200,
                short_id=0,
                uid=0,
                live_status=live_state["value"],
                title="测试直播",
                uploader_name="测试主播",
            )

    starts: list[int] = []

    async def fake_start(db_id: int, _auto_analyze: bool, _auto_render: bool, **kwargs: object) -> None:
        starts.append(db_id)

    monkeypatch.setattr("app.sources.bilibili.source.BilibiliLiveClient", lambda **_kwargs: FakeClient())
    monkeypatch.setattr("app.sources.bilibili.source.get_bilibili_cookie", lambda: "")
    monkeypatch.setattr(rooms_service, "recorder_manager", manager)
    monitor = live_monitor_module.LiveMonitor()
    monitor._stop = asyncio.Event()  # noqa: SLF001
    monkeypatch.setattr(monitor, "_start_recording", fake_start)

    from app.plugins.live_source import LiveStatus

    try:
        await monitor._check_all()
        await bili_live_feed.ready(monitor, room_id)
        assert starts == []
        live_state["value"] = 0
        await bili_live_feed.send(LiveStatus.OFFLINE)
        assert starts == []
        with get_session() as db:
            room = db.get(LiveRoom, room_id)
            assert room is not None
            assert load_room_config(room)["recording_wait_for_next_live"] is False
        live_state["value"] = 1
        await bili_live_feed.send(LiveStatus.LIVE)
        assert starts == [room_id]
    finally:
        await monitor.stop()
