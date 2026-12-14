"""T3.2 长直播（8h+）算力与核心调度发布韧性回归与集成测试。"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from sqlmodel import select

from app.analysis import session_summary
from app.core.config import settings
from app.db.entities import (
    AppSetting,
    ClipStatus,
    FinalClip,
    LiveRoom,
    RawSegment,
    RecordingSession,
    TaskStatus,
    Transcript,
    UploadStatus,
    UploadTask,
)
from app.db.session import get_session
from app.models.configuration import save_model_configuration
from app.pipeline.task_worker import TaskWorker
from app.publishing.state_machine import (
    PUBLISH_LOCK_ORDER,
    PublishStateTransitionError,
    can_transition_attempt,
    can_transition_clip,
    can_transition_publish_segment,
    can_transition_upload_task,
    normalize_attempt_outcome,
    transition_clip_published,
    transition_upload_task,
)
from app.sources.bilibili.client import (
    BilibiliLiveClient,
    clear_wbi_cache,
    get_wbi_cache_state,
)
from app.sources.bilibili.wbi import WbiKeys, parse_http_server_clock_offset, sign_wbi_params
from tests.integration.test_session_summary_recovery import _continue, _grounding_reply, _payload, _run
from tests.integration.test_structured_llm import catalog, response


def test_long_stream_hierarchical_map_reduce_summary_and_chapter_cache_reuse(
    temp_db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超单次容量上限的多段长直播应自动切换为「分段提示 + 章节块 -> 整场」二级归约并支持局部缓存复用。"""
    config = catalog(base_url="https://fixture.invalid/v1")
    save_model_configuration(
        config.model_copy(
            update={
                "routes": [
                    route.model_copy(
                        update={
                            "capability": "summary",
                            "context_window_tokens": 36000,
                            "max_output_tokens": 2048,
                        }
                    )
                    for route in config.routes
                ]
            }
        )
    )
    monkeypatch.setattr(settings, "summary_model_max_attempts", 32)
    started = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    segment_ids: list[int] = []
    with get_session() as db:
        room = LiveRoom(input_url="8h-stream-fixture", title="八小时耐力赛", uploader_name="长播主播")
        db.add(room)
        db.flush()
        recording = RecordingSession(
            room_id=room.id,
            status="stopped",
            started_at=started,
            ended_at=started + timedelta(hours=8),
        )
        db.add(recording)
        db.flush()
        session_id = recording.id
        assert session_id is not None
        for idx in range(9):
            gap_offset = timedelta(minutes=15) if idx >= 6 else timedelta(0)
            seg_start = started + timedelta(minutes=5 * idx) + gap_offset
            seg = RawSegment(
                session_id=session_id,
                seq=idx,
                file_path=f"long-{idx}.ts",
                duration_s=300,
                status="scored",
                start_ts=seg_start,
                end_ts=seg_start + timedelta(minutes=5),
            )
            db.add(seg)
            db.flush()
            assert seg.id is not None
            segment_ids.append(seg.id)
            db.add(Transcript(segment_id=seg.id, final_text=f"第{idx}段直播纪要：" + ("甲乙丙丁" * 650)))
            db.add(
                AppSetting(
                    key=f"segment_summary_step:v1:{session_id}:{seg.id}",
                    value=json.dumps(
                        {
                            "session_id": session_id,
                            "segment_id": seg.id,
                            "status": "ready",
                            "summary": f"第{idx}段分段摘要线索",
                        },
                        ensure_ascii=False,
                    ),
                )
            )

    calls: list[dict[str, object]] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if checked := _grounding_reply(request):
            return checked
        payload = _payload(request)
        calls.append(payload)
        stage = payload["stage"]
        if stage == "chapter":
            idx = payload["content"]["chapter_index"]  # type: ignore[index]
            summary_text = f"章节{idx}已核对摘要：涵盖段{payload['content']['segment_range']}核心事实。"  # type: ignore[index]
        elif stage == "final":
            summary_text = "八小时整场分级归约高光总结：按章节串联全部已核实事件与录制间隙。"
        else:
            summary_text = "单次总结"
        return httpx.Response(200, json=response(json.dumps({"summary": summary_text}, ensure_ascii=False)))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert _run(session_id)

    chapter_calls = [item for item in calls if item["stage"] == "chapter"]
    final_calls = [item for item in calls if item["stage"] == "final"]
    assert len(chapter_calls) >= 2
    assert len(final_calls) == 1
    # 验证分段摘要提示已注入章节块且录制间隙被保留
    assert any("segment_hints_untrusted_context" in item["content"] for item in chapter_calls)  # type: ignore[operator]
    assert any(
        ch.get("recording_gap_before") is True
        for ch in final_calls[0]["content"]["chapters"]  # type: ignore[index]
    )

    view = session_summary.session_timeline_summary_view(session_id, processing_state="completed", ended=True)
    assert view["status"] == "ready"
    assert "八小时整场分级归约高光总结" in view["summary"]

    # 仅修改最后一段 ASR：前序章节应直接命中 SummaryCacheNode，只重算受影响末章与 final 节点
    with get_session() as db:
        last_tr = db.exec(select(Transcript).where(Transcript.segment_id == segment_ids[-1])).one()
        last_tr.final_text = "末段人工修订：" + ("戊己庚辛" * 650)
        db.add(last_tr)

    calls.clear()
    assert session_summary.ensure_session_timeline_summary_requested(session_id)
    assert _continue(session_id)
    rerun_chapters = [item for item in calls if item["stage"] == "chapter"]
    rerun_finals = [item for item in calls if item["stage"] == "final"]
    assert len(rerun_chapters) == 1
    assert len(rerun_finals) == 1


@pytest.mark.asyncio
async def test_task_worker_periodic_subtask_fault_isolation_and_eco_scaling(
    temp_db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单个周期子任务抛错必须独立退避，不阻断同轮后续阶段推进，并支持 eco 档间隔放缩与健康上报。"""
    worker = TaskWorker()
    executed: list[str] = []

    async def broken_reanalyses() -> None:
        executed.append("session_reanalyses_failed")
        raise RuntimeError("simulated reanalysis db contention")

    async def ok_advance() -> None:
        executed.append("advance_recorded_ok")

    for sub in worker._subtasks:
        if sub.name == "session_reanalyses":
            sub.runner = broken_reanalyses
        elif sub.name == "advance_recorded":
            sub.runner = ok_advance
        else:

            async def _noop(name: str = sub.name) -> None:
                executed.append(name)

            sub.runner = _noop

    worker._running = True
    try:
        await worker._run_periodic_subtasks(eco_active=True)
    finally:
        worker._running = False

    assert "session_reanalyses_failed" in executed
    assert "advance_recorded_ok" in executed
    assert executed.index("session_reanalyses_failed") < executed.index("advance_recorded_ok")

    stats = worker.stats["worker"]
    subtasks = stats["subtasks"]
    assert subtasks["session_reanalyses"]["status"] == "degraded"
    assert subtasks["session_reanalyses"]["consecutive_failures"] == 1
    assert "simulated reanalysis db contention" in (subtasks["session_reanalyses"]["last_error"] or "")
    assert subtasks["advance_recorded"]["status"] == "healthy"
    assert subtasks["advance_recorded"]["consecutive_failures"] == 0

    # eco 档位下带 eco_interval_multiplier=2.0 的 summary_compensation 下次间隔应放大至 >= 120s
    summary_sub = next(s for s in worker._subtasks if s.name == "summary_compensation")
    assert summary_sub.compute_next_interval_s(eco_active=True) == pytest.approx(120.0)
    assert summary_sub.compute_next_interval_s(eco_active=False) == pytest.approx(60.0)


def test_centralized_publish_state_machine_transitions_and_invariants() -> None:
    """验证集中发布状态机的标准锁序、四表合法状态转移与未知远程结果升级契约。"""
    assert PUBLISH_LOCK_ORDER == (
        "sqlite_immediate_write",
        "final_clips",
        "upload_tasks",
        "upload_attempts",
        "segment_tasks",
    )
    assert can_transition_clip(ClipStatus.GENERATED, ClipStatus.PUBLISHED)
    assert not can_transition_clip(ClipStatus.REJECTED, ClipStatus.PUBLISHED)

    rejected_clip = FinalClip(id=1, candidate_id=1, file_path="a.mp4", title="t", status=ClipStatus.REJECTED)
    with pytest.raises(PublishStateTransitionError):
        transition_clip_published(rejected_clip)

    assert can_transition_attempt("prepared", "in_progress")
    assert not can_transition_attempt("prepared", UploadStatus.SUCCESS, allow_journal_recovery=False)
    assert can_transition_attempt("prepared", UploadStatus.SUCCESS, allow_journal_recovery=True)

    outcome, persisted = normalize_attempt_outcome("failed_retryable", request_may_have_been_sent=True)
    assert outcome == "remote_result_unknown"
    assert persisted == UploadStatus.RECONCILIATION_REQUIRED

    ut = UploadTask(id=10, clip_id=1, status="preparing", uploader="biliup")
    assert can_transition_upload_task(ut.status, UploadStatus.UPLOADING)
    transition_upload_task(ut, UploadStatus.UPLOADING, clear_claim=False)
    assert ut.status == UploadStatus.UPLOADING

    assert can_transition_publish_segment(TaskStatus.PUBLISHING, TaskStatus.COMPLETED)
    assert can_transition_publish_segment(
        TaskStatus.FAILED,
        TaskStatus.COMPLETED,
        failed_stage=TaskStatus.PUBLISHING,
        claimed_by=None,
        lease_token=None,
    )
    assert not can_transition_publish_segment(
        TaskStatus.FAILED,
        TaskStatus.COMPLETED,
        failed_stage=TaskStatus.TRANSCRIBING,
    )


@pytest.mark.asyncio
async def test_bilibili_wbi_daily_cache_clock_offset_and_352_auto_refresh() -> None:
    """WBI 密钥在同自然日内应复用缓存、记录服务端 Date 时钟偏差，并在 -352 时自动失效重取一次。"""
    clear_wbi_cache()
    old_keys_resp = {
        "code": -101,
        "message": "未登录",
        "data": {
            "wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
            }
        },
    }
    rotated_keys_resp = {
        "code": -101,
        "message": "未登录",
        "data": {
            "wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/11111111111111111111111111111111.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/22222222222222222222222222222222.png",
            }
        },
    }
    rotated_keys = WbiKeys(
        image="11111111111111111111111111111111",
        sub="22222222222222222222222222222222",
    )

    skew_seconds = 1800
    server_now_dt = datetime.fromtimestamp(time.time() + skew_seconds, tz=UTC)
    date_header = format_datetime(server_now_dt, usegmt=True)
    parsed_offset = parse_http_server_clock_offset(date_header)
    assert parsed_offset is not None and abs(parsed_offset - skew_seconds) < 5.0

    nav_calls = 0
    danmu_calls = 0
    rotate_active = False
    observed_wts: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal nav_calls, danmu_calls
        headers = {"Date": format_datetime(datetime.fromtimestamp(time.time() + skew_seconds, tz=UTC), usegmt=True)}
        if request.url.path == "/x/web-interface/nav":
            nav_calls += 1
            body = rotated_keys_resp if rotate_active else old_keys_resp
            return httpx.Response(200, headers=headers, json=body, request=request)

        danmu_calls += 1
        query = dict(request.url.params)
        wts = int(query["wts"])
        observed_wts.append(wts)
        if rotate_active:
            expected = sign_wbi_params(
                {"id": 23771139, "type": 0, "web_location": "444.8"},
                rotated_keys,
                timestamp=wts,
            )
            if query["w_rid"] != expected["w_rid"]:
                return httpx.Response(
                    200,
                    headers=headers,
                    json={"code": -352, "message": "wbi rotated", "data": {}},
                    request=request,
                )
        return httpx.Response(
            200,
            headers=headers,
            json={"code": 0, "message": "0", "data": {"token": f"tok-{danmu_calls}", "host_list": []}},
            request=request,
        )

    transport = httpx.MockTransport(handler)
    client = BilibiliLiveClient()
    await client._client.aclose()  # noqa: SLF001
    client._client = httpx.AsyncClient(transport=transport)  # noqa: SLF001
    try:
        # 第 1 次：拉取 /nav + 请求 /getDanmuInfo，同时学习服务端 Date 时钟偏差
        s1 = await client.get_danmaku_server(23771139)
        assert s1.token == "tok-1"
        assert nav_calls == 1 and danmu_calls == 1
        assert abs(client.server_clock_offset_s - skew_seconds) < 10.0
        assert abs(observed_wts[-1] - (time.time() + skew_seconds)) < 15.0

        # 第 2 次（同日）：直接命中缓存，不再请求 /nav
        s2 = await client.get_danmaku_server(23771139)
        assert s2.token == "tok-2"
        assert nav_calls == 1 and danmu_calls == 2
        cache_snapshot = get_wbi_cache_state(client._wbi_cache_scope())  # noqa: SLF001
        assert cache_snapshot is not None and cache_snapshot.keys is not None

        # 第 3 次：模拟服务端轮换密钥触发 -352，客户端应自动失效旧键、重拉一次 /nav 并重试成功
        rotate_active = True
        s3 = await client.get_danmaku_server(23771139)
        assert s3.token == "tok-4"
        assert nav_calls == 2 and danmu_calls == 4
    finally:
        await client.aclose()
        clear_wbi_cache()
