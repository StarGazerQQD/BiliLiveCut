"""Web 控制台 API 测试(FastAPI TestClient,不发起真实网络/录制)。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

if TYPE_CHECKING:
    from pathlib import Path

    from _pytest.monkeypatch import MonkeyPatch


def test_api_headers_cover_early_responses_and_preserve_docs(temp_db: None) -> None:
    from app.web.main import app
    from app.web.security_headers import SECURITY_HEADERS

    with TestClient(app) as client:
        for response, status in (
            (client.get("/auth/status"), 200),
            (client.get("/api/unknown-url"), 404),
            (client.put("/api/settings", content=b"a", headers={"Content-Length": "99999999"}), 413),
        ):
            assert response.status_code == status
            for key, value in SECURITY_HEADERS.items():
                assert response.headers.get_list(key) == [value]
        docs = client.get("/docs")
        assert docs.status_code == 200
        assert "content-security-policy" not in docs.headers
        assert docs.headers["x-frame-options"] == "DENY"


def test_dashboard_and_room_crud(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """概览、添加直播间(mock 取流)、调阈值等核心 API 正常工作。"""
    from app.sources.bilibili.client import BilibiliLiveClient, RoomInfo
    from app.web.main import app
    from app.web.services import rooms as room_service

    async def fake_room_info(self: BilibiliLiveClient, url: str, *, include_detail: bool = True) -> RoomInfo:  # noqa: ANN001
        return RoomInfo(
            room_id=12345,
            short_id=0,
            uid=1,
            live_status=0,
            title="测试直播间",
            uploader_name="测试主播",
        )

    monkeypatch.setattr(BilibiliLiveClient, "get_room_info", fake_room_info)
    monkeypatch.setattr(room_service.settings, "highlight_threshold", 0.45)
    monkeypatch.setattr(room_service.settings, "highlight_review_threshold", 0.40)
    monkeypatch.setattr(room_service.settings, "highlight_auto_approve_threshold", 0.72)
    monkeypatch.setattr(room_service.settings, "auto_publish_threshold", 0.80)

    with TestClient(app) as client:
        # 初始概览
        r = client.get("/api/dashboard")
        assert r.status_code == 200
        assert r.json()["counts"]["candidates"] == 0

        # 添加直播间(已授权)
        r = client.post(
            "/api/rooms",
            json={"url": "https://live.bilibili.com/12345", "authorized": True},
        )
        assert r.status_code == 200
        db_id = r.json()["id"]
        assert r.json()["room_id"] == 12345
        assert r.json()["title"] == "测试直播间"
        assert r.json()["uploader_name"] == "测试主播"

        # 出现在概览中
        rooms = client.get("/api/dashboard").json()["rooms"]
        created_room = next(rm for rm in rooms if rm["id"] == db_id)
        assert created_room["highlight_threshold"] == pytest.approx(0.45)
        assert created_room["review_threshold"] == pytest.approx(0.40)
        assert created_room["auto_approve_threshold"] == pytest.approx(0.72)
        assert created_room["auto_publish_threshold"] == pytest.approx(0.80)

        for field in ("highlight_threshold", "auto_publish_threshold"):
            for value in ("-0.01", "1.01", "1e309", "-1e309", '"NaN"'):
                invalid = client.patch(
                    f"/api/rooms/{db_id}",
                    content=f'{{"{field}": {value}}}',
                    headers={"content-type": "application/json"},
                )
                assert invalid.status_code == 422
            after = next(item for item in client.get("/api/dashboard").json()["rooms"] if item["id"] == db_id)
            assert after[field] == created_room[field]
            for boundary in (0.0, 1.0):
                assert client.patch(f"/api/rooms/{db_id}", json={field: boundary}).status_code == 200
                rooms = client.get("/api/dashboard").json()["rooms"]
                assert next(item[field] for item in rooms if item["id"] == db_id) == boundary

        # 调整阈值与模式
        r = client.patch(f"/api/rooms/{db_id}", json={"highlight_threshold": 0.7})
        assert r.status_code == 200
        r = client.patch(
            f"/api/rooms/{db_id}",
            json={"room_config": {"highlight_scorer_mode": "shadow"}},
        )
        assert r.status_code == 200
        room_payload = next(item for item in client.get("/api/dashboard").json()["rooms"] if item["id"] == db_id)
        assert room_payload["room_config"]["highlight_scorer_mode"] == "shadow"
        assert abs(r.json()["highlight_threshold"] - 0.7) < 1e-6


def test_room_pipeline_switches_are_independently_configurable(temp_db: None) -> None:
    """Portable Web API 应完整暴露五个房间级流水线开关。"""
    from app.db.entities import LiveRoom
    from app.db.session import get_session
    from app.web.main import app

    with get_session() as db:
        room = LiveRoom(input_url="switches", room_id=23456, authorized=True)
        db.add(room)
        db.flush()
        room_id = room.id
    assert room_id is not None

    with TestClient(app) as client:
        response = client.patch(
            f"/api/rooms/{room_id}",
            json={
                "auto_record": True,
                "auto_analyze": True,
                "auto_render": True,
                "auto_approve": True,
                "auto_upload": True,
                "auto_approve_threshold": 0.88,
                "review_threshold": 0.56,
            },
        )

    assert response.status_code == 200
    with get_session() as db:
        updated = db.get(LiveRoom, room_id)
        assert updated is not None
        assert updated.auto_record is True
        assert updated.auto_analyze is True
        assert updated.auto_render is True
        assert updated.auto_approve is True
        assert updated.auto_upload is True
        assert updated.auto_approve_threshold == pytest.approx(0.88)
        assert updated.review_threshold == pytest.approx(0.56)


def test_room_patch_distinguishes_missing_room_and_recording_conflict(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    """录制中锁定字段返回冲突，只有不存在的直播间返回 404。"""
    from app.db.entities import LiveRoom
    from app.db.session import get_session
    from app.web.main import app
    from app.web.services import rooms as rooms_service

    with get_session() as db:
        room = LiveRoom(input_url="recording-room", room_id=34567, authorized=True)
        db.add(room)
        db.flush()
        room_id = room.id
    assert room_id is not None

    def fake_is_running(_db_id: int) -> bool:
        return True

    monkeypatch.setattr(rooms_service.recorder_manager, "is_running", fake_is_running)

    with TestClient(app) as client:
        conflict = client.patch(f"/api/rooms/{room_id}", json={"schedule_enabled": True})
        allowed = client.patch(f"/api/rooms/{room_id}", json={"highlight_threshold": 0.72})
        invalid = client.patch(
            f"/api/rooms/{room_id}",
            json={"room_config": {"highlight_scorer_mode": "invalid"}},
        )
        missing = client.patch("/api/rooms/999999", json={"highlight_threshold": 0.72})

    assert conflict.status_code == 409
    assert "正在录制" in conflict.json()["detail"]
    assert allowed.status_code == 200
    assert invalid.status_code == 400
    assert missing.status_code == 404
    assert "房间不存在" in missing.json()["detail"]


def test_add_room_requires_authorization(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """未确认授权时添加直播间返回 400。"""
    from app.web.main import app

    with TestClient(app) as client:
        r = client.post("/api/rooms", json={"url": "123", "authorized": False})
        assert r.status_code == 400


def test_start_unauthorized_room_returns_400(temp_db: None) -> None:
    """对未授权房间启动录制应被拒绝(400)。"""
    from app.db.entities import LiveRoom
    from app.db.session import get_session
    from app.web.main import app

    with get_session() as db:
        room = LiveRoom(input_url="x", room_id=1, authorized=False)
        db.add(room)
        db.flush()
        rid = room.id

    with TestClient(app) as client:
        r = client.post(f"/api/rooms/{rid}/start", json={"pipeline": False})
        assert r.status_code == 400


def test_candidate_listing_and_reject(temp_db: None) -> None:
    """候选拒绝应同步终结任务，并从成品队列隐藏关联切片。"""
    from sqlmodel import select

    from app.db.entities import (
        CandidateStatus,
        ClipStatus,
        FinalClip,
        HighlightCandidate,
        HighlightEvent,
        ReviewStatus,
        SegmentTask,
        TaskStatus,
    )
    from app.db.session import get_session
    from app.web.main import app

    now = datetime.now(UTC)
    with get_session() as db:
        cand = HighlightCandidate(
            session_id=1,
            peak_ts=now,
            start_ts=now,
            end_ts=now + timedelta(seconds=30),
            highlight_score=0.8,
            reason="测试候选",
            dedup_hash="web-candidate-listing",
        )
        db.add(cand)
        db.flush()
        cid = cand.id
        assert cid is not None
        event = HighlightEvent(candidate_id=cid, session_id=1)
        db.add(event)
        unreviewed = HighlightCandidate(
            session_id=1,
            peak_ts=now,
            start_ts=now,
            end_ts=now + timedelta(seconds=10),
            dedup_hash="web-candidate-without-event",
        )
        db.add(unreviewed)
        clip = FinalClip(candidate_id=cid, file_path="candidate-reviewing.mp4", status=ClipStatus.REVIEWING)
        db.add(clip)
        db.flush()
        clip_id = clip.id
        task = SegmentTask(
            segment_id=9002,
            session_id=1,
            candidate_id=cid,
            clip_id=clip_id,
            stage=TaskStatus.AWAITING_PUBLISH_CONFIRMATION,
        )
        db.add(task)
        db.flush()
        task_id = task.id
        unreviewed_id = unreviewed.id
    assert clip_id is not None
    assert task_id is not None

    with TestClient(app) as client:
        rows = client.get("/api/candidates").json()
        assert any(c["id"] == cid for c in rows)
        item = next(c for c in rows if c["id"] == cid)
        assert item["score"] == item["highlight_score"] == 0.8
        assert datetime.fromisoformat(item["start_ts"]) == now
        assert datetime.fromisoformat(item["end_ts"]) == now + timedelta(seconds=30)
        assert item["review_status"] == ReviewStatus.PENDING
        assert next(c for c in rows if c["id"] == unreviewed_id)["review_status"] is None
        assert client.get("/api/candidates?limit=1").json() == [item]

        r = client.post(f"/api/candidates/{cid}/reject")
        assert r.status_code == 200

        rejected = client.get("/api/candidates?status=rejected").json()
        assert any(c["id"] == cid for c in rejected)
        clips = client.get("/api/clips").json()
        assert all(clip["id"] != clip_id for clip in clips)

    with get_session() as db:
        candidate = db.get(HighlightCandidate, cid)
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == cid)).one()
        clip = db.get(FinalClip, clip_id)
        task = db.get(SegmentTask, task_id)
    assert candidate is not None and candidate.status == CandidateStatus.REJECTED
    assert event.review_status == ReviewStatus.REJECTED
    assert clip is not None and clip.status == ClipStatus.REJECTED
    assert task is not None and task.stage == TaskStatus.CANCELLED


def test_trends_endpoint(temp_db: None) -> None:
    """网感资料库接口返回概览结构;未启用时 enabled=False。"""
    from app.web.main import app

    with TestClient(app) as client:
        r = client.get("/api/trends")
        assert r.status_code == 200
        data = r.json()
        assert "enabled" in data
        assert "items" in data
        assert "keywords" in data


def test_danmaku_overview(temp_db: None) -> None:
    """没有场次采集证据时，弹幕概览应明确不可用。"""
    from app.web.main import app

    with TestClient(app) as client:
        r = client.get("/api/danmaku")
        assert r.status_code == 200
        data = r.json()
        assert data["available"] is False
        assert data["total"] == 0 and data["sessions"] == []
        assert "recent" in data
        assert "sessions" in data


def test_session_history_and_lists_can_select_old_recordings(temp_db: None) -> None:
    """场次历史不得受最近条数挤压，转写和弹幕都可按旧场次查询。"""
    from app.db.entities import Danmaku, LiveRoom, RawSegment, RecordingSession, Transcript
    from app.db.session import get_session
    from app.web.main import app

    with get_session() as db:
        room = LiveRoom(
            input_url="history-room",
            room_id=778899,
            uploader_name="历史主播",
            title="当前直播标题",
            authorized=True,
        )
        db.add(room)
        db.flush()
        old_session = RecordingSession(
            room_id=int(room.id),
            status="stopped",
            started_at=datetime(2026, 8, 1, 10, 0, tzinfo=UTC),
            ended_at=datetime(2026, 8, 1, 12, 0, tzinfo=UTC),
        )
        recent_session = RecordingSession(
            room_id=int(room.id),
            status="stopped",
            started_at=datetime(2026, 8, 19, 10, 0, tzinfo=UTC),
            ended_at=datetime(2026, 8, 19, 11, 0, tzinfo=UTC),
        )
        db.add(old_session)
        db.add(recent_session)
        db.flush()
        old_segment = RawSegment(session_id=int(old_session.id), seq=0, file_path="old.ts")
        recent_segment = RawSegment(session_id=int(recent_session.id), seq=0, file_path="recent.ts")
        db.add(old_segment)
        db.add(recent_segment)
        db.flush()
        db.add(Transcript(segment_id=int(old_segment.id), final_text="旧场次转写"))
        db.add(Transcript(segment_id=int(recent_segment.id), final_text="新场次转写"))
        db.add(
            Danmaku(
                session_id=int(old_session.id),
                room_id=778899,
                content="旧场次弹幕",
            )
        )
        db.add(
            Danmaku(
                session_id=int(recent_session.id),
                room_id=778899,
                content="新场次弹幕",
            )
        )
        old_session_id = int(old_session.id)
        recent_session_id = int(recent_session.id)

    with TestClient(app) as client:
        history_response = client.get("/api/sessions/history")
        transcripts_response = client.get(f"/api/transcripts?limit=500&session_id={old_session_id}")
        danmaku_response = client.get(f"/api/danmaku?limit=500&session_id={old_session_id}")

    assert history_response.status_code == 200
    history = history_response.json()
    assert [row["session_id"] for row in history] == [recent_session_id, old_session_id]
    assert history[1]["transcript_count"] == 1
    assert history[1]["danmaku_count"] == 1
    assert history[1]["started_at_gmt8"].startswith("2026-08-01T18:00:00")
    assert transcripts_response.status_code == 200
    assert [row["text"] for row in transcripts_response.json()] == ["旧场次转写"]
    assert danmaku_response.status_code == 200
    assert [row["content"] for row in danmaku_response.json()["recent"]] == ["旧场次弹幕"]


def test_task_listing_returns_worker_stats(temp_db: None) -> None:
    """任务列表接口应返回可序列化的 Worker 统计，而不是调用属性。"""
    from app.web.main import app

    with TestClient(app) as client:
        response = client.get("/api/tasks?limit=40")

    assert response.status_code == 200
    payload = response.json()
    assert payload["tasks"] == []
    assert isinstance(payload["stats"], dict)
    assert payload["stats"]["worker"]["transcribing"] == 0


def test_backend_does_not_serve_frontend_pages(temp_db: None) -> None:
    """页面由独立前端服务返回，FastAPI 只保留 API 和媒体。"""
    from app.web.main import app

    with TestClient(app) as client:
        for path in ("/", "/imports", "/settings", "/review/queue", "/collection/1"):
            response = client.get(path)
            assert response.status_code == 404
            assert response.headers["content-type"].startswith("application/json")
        assert client.get("/api/dashboard").status_code == 200


def test_llm_probe_rejects_duplicate_id_before_network_or_save(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    import httpx

    from app.analysis import llm_providers as provs
    from app.web.main import app

    async def unexpected(_transport: httpx.AsyncHTTPTransport, _request: httpx.Request) -> httpx.Response:
        pytest.fail("无效表单不应发送模型请求")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected)
    provider = {
        "id": "duplicate",
        "name": "测试连接",
        "model": "demo",
        "base_url": "https://example.invalid/v1",
        "api_key": "fixture",
    }
    with TestClient(app) as client:
        response = client.post("/api/llm-providers/test", json={"providers": [provider, provider]})
    assert response.status_code == 400
    assert "不能重复" in response.json()["detail"] and "fixture" not in response.text
    assert provs._read_raw() == []  # noqa: SLF001


def test_llm_connectivity_uses_unsaved_form_payload(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """模型连通测试应使用当前表单配置，无需先持久化。"""
    import json

    import httpx

    from app.analysis import llm_providers as provs
    from app.web.main import app

    requests: list[httpx.Request] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"] == "Bearer draft-secret"
        assert str(request.url) == "https://example.invalid/v1/chat/completions"
        payload = json.loads(request.content)
        assert payload["model"] == "draft-model"
        assert payload["messages"] == [{"role": "user", "content": "只回复 pong"}]
        assert payload["max_tokens"] == 4096
        return httpx.Response(
            200,
            json={
                "id": "draft-probe",
                "object": "chat.completion",
                "created": 1,
                "model": "draft-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)

    with TestClient(app) as client:
        response = client.post(
            "/api/llm-providers/test",
            json={
                "providers": [
                    {
                        "name": "草稿模型",
                        "base_url": "https://example.invalid/v1",
                        "model": "draft-model",
                        "api_key": "draft-secret",
                        "enabled": True,
                        "priority": 1,
                    }
                ]
            },
        )

    assert response.status_code == 200
    assert response.json()["results"] == [
        {"id": response.json()["results"][0]["id"], "name": "草稿模型", "ok": True, "detail": "pong"}
    ]
    assert len(requests) == 1
    assert provs._read_raw() == []  # noqa: SLF001


def test_llm_connectivity_rejects_empty_response(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """服务返回空正文时，连通测试必须显示失败而不是假阳性。"""
    from app.analysis import llm as llm_mod
    from app.web.main import app

    monkeypatch.setattr(llm_mod, "_complete", lambda *_args, **_kwargs: "  ")

    with TestClient(app) as client:
        response = client.post(
            "/api/llm-providers/test",
            json={
                "providers": [
                    {
                        "name": "空响应模型",
                        "base_url": "https://example.invalid/v1",
                        "model": "empty-model",
                        "api_key": "draft-secret",
                        "enabled": True,
                    }
                ]
            },
        )

    assert response.status_code == 200
    assert response.json()["results"][0]["ok"] is False
    assert "未返回可用正文" in response.json()["results"][0]["detail"]


def test_backend_does_not_serve_frontend_routes_or_assets(temp_db: None) -> None:
    """页面与静态文件由独立前端服务提供。"""
    from app.web.main import app

    with TestClient(app) as client:
        for path in ("/rooms", "/assets/index.js", "/media-auth.js"):
            assert client.get(path).status_code == 404


def test_notification_api_preserves_unix_seconds_and_cursor(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from collections import deque
    from contextlib import closing

    from app.web.main import app
    from app.web.services import notifications

    monkeypatch.setattr(notifications, "_NOTIFICATIONS", deque(maxlen=200))
    monkeypatch.setattr(notifications, "_NOTIFICATION_SEQ", 0)
    notifications.push_notification("示例")
    original = notifications.get_notifications()[0]
    with closing(TestClient(app)) as client:
        item = client.get("/api/notifications").json()[0]
        assert item["created_at"] == original["created_at"]
        assert client.get("/api/notifications", params={"since_id": item["id"]}).json() == []


def test_settings_toggle_and_uploads(temp_db: None, monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """上传开关默认关闭,可切换;上传队列与打开目录接口工作。"""
    from app.web.main import app

    # 避免测试真的打开文件管理器窗口。
    from app.web.services import clips

    monkeypatch.setattr(clips, "open_path", lambda p: True)
    monkeypatch.setenv("BLC_APP_ROOT", str(tmp_path))
    monkeypatch.setenv("BLC_WEB_PORT", "8000")

    with TestClient(app) as client:
        s = client.get("/api/settings").json()
        assert s["recording_pipeline_enabled"] is True
        assert s["recording_pipeline_overridden"] is False
        assert s["transcript_llm_refine_enabled"] is True
        assert s["transcript_llm_refine_overridden"] is False
        assert s["asr_task_max_concurrency"] == 1
        assert s["asr_task_max_concurrency_overridden"] is False
        assert s["web_port"] == 8000
        assert s["current_web_port"] == 8000
        assert s["restart_required"] is False
        assert s["biliup_enabled"] is False
        assert s["upload_active"] is False

        saved = client.patch(
            "/api/settings/configuration",
            json={
                "values": {
                    "recording_pipeline_enabled": False,
                    "transcript_llm_refine_enabled": False,
                    "asr_task_max_concurrency": 3,
                    "biliup_enabled": True,
                }
            },
        )
        assert saved.status_code == 200
        s2 = client.patch("/api/settings/port", json={"web_port": 8080}).json()
        assert s2["recording_pipeline_enabled"] is False
        assert s2["recording_pipeline_overridden"] is True
        assert s2["transcript_llm_refine_enabled"] is False
        assert s2["transcript_llm_refine_overridden"] is True
        assert s2["asr_task_max_concurrency"] == 3
        assert s2["asr_task_max_concurrency_overridden"] is True
        assert s2["web_port"] == 8080
        assert s2["current_web_port"] == 8000
        assert s2["restart_required"] is True
        assert s2["biliup_enabled"] is True
        assert s2["upload_active"] is True

        assert client.get("/api/uploads").json() == []
        assert client.get("/api/notifications").json() == []

        r = client.post("/api/open-clips-dir")
        assert r.status_code == 200
        assert "clips_dir" in r.json()

        invalid = client.patch("/api/settings/configuration", json={"values": {"asr_task_max_concurrency": 9}})
        assert invalid.status_code == 400

        config_path = tmp_path / "config" / "launcher.json"
        before = config_path.read_bytes()
        invalid_port = client.patch("/api/settings/port", json={"web_port": 0})
        assert invalid_port.status_code == 400
        assert config_path.read_bytes() == before

        monkeypatch.setenv("BLC_WEB_PORT", "8080")
        restarted = client.get("/api/settings").json()
        assert restarted["current_web_port"] == 8080
        assert restarted["restart_required"] is False


def test_transcript_api_exposes_summary_and_raw_asr(temp_db: None) -> None:
    """实时转写接口应返回整理结果、原始 ASR 和对应源 TS 文件名。"""
    import json

    from app.db.entities import RawSegment, Transcript
    from app.db.session import get_session
    from app.web.main import app

    with get_session() as db:
        db.add(
            RawSegment(
                id=9,
                session_id=1,
                seq=7,
                file_path=r"C:\recordings\room\part000_00007.ts",
            )
        )
        db.add(
            Transcript(
                segment_id=9,
                language="zh",
                final_text="原始没有标点的转写",
                base_text="原始没有标点的转写",
                primary_backend="funasr-nano",
                auxiliary_json=json.dumps(
                    {
                        "transcript_refinement": {
                            "version": 1,
                            "applied": True,
                            "clean_text": "整理后的可读正文。",
                            "summary": "片段摘要",
                        }
                    },
                    ensure_ascii=False,
                ),
            )
        )

    with TestClient(app) as client:
        row = client.get("/api/transcripts?limit=1").json()[0]

    assert row["text"] == "整理后的可读正文。"
    assert row["raw_text"] == "原始没有标点的转写"
    assert row["summary"] == "片段摘要"
    assert row["llm_refined"] is True
    assert row["primary_backend"] == "funasr-nano"
    assert row["source_file_name"] == "part000_00007.ts"
    assert "file_path" not in row


def test_transcript_api_handles_missing_source_segment(temp_db: None) -> None:
    """历史转写缺少原始片段时应返回空文件名，而不是暴露错误路径。"""
    from app.db.entities import Transcript
    from app.db.session import get_session
    from app.web.main import app

    with get_session() as db:
        db.add(Transcript(segment_id=999, final_text="历史转写"))

    with TestClient(app) as client:
        row = client.get("/api/transcripts?limit=1").json()[0]

    assert row["text"] == "历史转写"
    assert row["source_file_name"] is None
    assert "file_path" not in row


def test_transcript_source_mp4_endpoint_serves_controlled_export(
    temp_db: None,
    tmp_path,
    monkeypatch: MonkeyPatch,
) -> None:
    """源 TS 导出接口只能返回服务层生成的受控 MP4。"""
    from app.db.entities import RawSegment, Transcript
    from app.db.session import get_session
    from app.web.main import app
    from app.web.services import transcripts as transcript_service

    exported = tmp_path / "segment_9_export.mp4"
    exported.write_bytes(b"mp4-fixture")
    with get_session() as db:
        db.add(RawSegment(id=9, session_id=1, seq=7, file_path=str(tmp_path / "source.ts")))
        transcript = Transcript(segment_id=9, final_text="原片导出")
        db.add(transcript)
        db.flush()
        transcript_id = transcript.id
    monkeypatch.setattr(transcript_service, "remux_transcript_source", lambda _transcript_id: exported)

    with TestClient(app) as client:
        response = client.get(f"/api/transcripts/{transcript_id}/source-mp4")

    assert response.status_code == 200
    assert response.content == b"mp4-fixture"
    assert response.headers["content-type"].startswith("video/mp4")
    assert "attachment" in response.headers["content-disposition"]


def test_transcript_source_mp4_endpoint_reports_missing_transcript(temp_db: None) -> None:
    """不存在的转写不能泄露或伪造原始媒体。"""
    from app.web.main import app

    with TestClient(app) as client:
        response = client.get("/api/transcripts/999/source-mp4")

    assert response.status_code == 404


def test_finished_session_timeline_api_exposes_and_regenerates_whole_summary(temp_db: None) -> None:
    """结束场次 API 应返回整场总结状态，并提供幂等重生成入口。"""
    from app.db.entities import LiveRoom, RecordingSession
    from app.db.session import get_session
    from app.web.main import app

    started_at = datetime(2026, 8, 12, 1, 0, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(input_url="summary-api", room_id=10086, uploader_name="总结主播")
        db.add(room)
        db.flush()
        assert room.id is not None
        recording = RecordingSession(
            room_id=room.id,
            status="stopped",
            started_at=started_at,
            ended_at=started_at + timedelta(hours=1),
        )
        db.add(recording)
        db.flush()
        assert recording.id is not None
        session_id = recording.id

    with TestClient(app) as client:
        timeline = client.get(f"/api/sessions/{session_id}/timeline")
        regenerate = client.post(f"/api/sessions/{session_id}/timeline-summary", json={})

    assert timeline.status_code == 200
    assert timeline.json()["whole_session_summary"]["status"] in {"pending", "generating", "ready"}
    assert regenerate.status_code == 200
    assert regenerate.json() == {"session_id": session_id, "requested": True}


def test_retranscribe_api_deletes_transcript_and_requeues_segment(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """无受保护下游资产时，重新识别应原子删除旧转写并重置任务。"""
    from app.db.entities import RawSegment, SegmentStatus, SegmentTask, TaskStatus, Transcript
    from app.db.session import get_session
    from app.pipeline import storage_lifecycle
    from app.web.main import app

    # 本测试验证接口入队事务；调度/转写由独立集成测试覆盖。
    monkeypatch.setattr(storage_lifecycle, "is_safe_for_new_tasks", lambda: False)

    with get_session() as db:
        segment = RawSegment(session_id=1, seq=1, file_path="segment.ts", status=SegmentStatus.SCORED)
        db.add(segment)
        db.flush()
        transcript = Transcript(segment_id=segment.id, final_text="被污染的旧转写")
        db.add(transcript)
        task = SegmentTask(
            segment_id=segment.id,
            session_id=segment.session_id,
            stage=TaskStatus.COMPLETED,
            pipeline_key=f"pipeline:{segment.id}",
        )
        db.add(task)
        db.flush()
        transcript_id = transcript.id
        task_id = task.id
        segment_id = segment.id

    with TestClient(app) as client:
        response = client.post(f"/api/transcripts/{transcript_id}/retranscribe")

    assert response.status_code == 200
    assert response.json() == {"task_id": task_id, "segment_id": segment_id}
    with get_session() as db:
        assert db.get(Transcript, transcript_id) is None
        segment = db.get(RawSegment, segment_id)
        task = db.get(SegmentTask, task_id)
        assert segment is not None and segment.status == SegmentStatus.RECORDED
        assert task is not None and task.stage == TaskStatus.QUEUED_FOR_TRANS
        assert task.candidate_id is None
        assert task.event_id is None
        assert task.completed_at is None


def test_retranscribe_api_cleans_only_automatic_unrendered_analysis(temp_db: None) -> None:
    """未人工处理且未渲染的候选、事件和自动主题关联可随污染转写重建。"""
    from datetime import UTC, datetime, timedelta

    from app.db.entities import (
        HighlightCandidate,
        HighlightEvent,
        HighlightTopic,
        RawSegment,
        SegmentTask,
        TaskStatus,
        Topic,
        Transcript,
    )
    from app.db.session import get_session
    from app.web.main import app

    now = datetime.now(UTC)
    with get_session() as db:
        segment = RawSegment(session_id=2, seq=1, file_path="segment.ts")
        db.add(segment)
        db.flush()
        transcript = Transcript(segment_id=segment.id, final_text="等一下" * 100)
        candidate = HighlightCandidate(
            session_id=2,
            peak_ts=now,
            start_ts=now,
            end_ts=now + timedelta(seconds=30),
            dedup_hash="auto-retranscribe-test",
        )
        topic = Topic(session_id=2, title="自动主题")
        db.add(candidate)
        db.add(topic)
        db.flush()
        event = HighlightEvent(candidate_id=candidate.id, session_id=2, topic_id=topic.id, review_by="auto")
        db.add(event)
        db.flush()
        membership = HighlightTopic(event_id=event.id, topic_id=topic.id, confidence=0.8)
        task = SegmentTask(
            segment_id=segment.id,
            session_id=2,
            stage=TaskStatus.AWAITING_REVIEW,
            candidate_id=candidate.id,
            event_id=event.id,
            pipeline_key=f"pipeline:{segment.id}",
        )
        db.add(transcript)
        db.add(membership)
        db.add(task)
        db.flush()
        transcript_id = transcript.id
        candidate_id = candidate.id
        event_id = event.id
        membership_id = membership.id

    with TestClient(app) as client:
        response = client.post(f"/api/transcripts/{transcript_id}/retranscribe")

    assert response.status_code == 200
    with get_session() as db:
        assert db.get(Transcript, transcript_id) is None
        assert db.get(HighlightCandidate, candidate_id) is None
        assert db.get(HighlightEvent, event_id) is None
        assert db.get(HighlightTopic, membership_id) is None


def test_retranscribe_after_automatic_reanalysis_rejection(
    temp_db: None, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    from contextlib import closing

    from sqlmodel import select

    from app.analysis.editorial_reanalysis import commit_reanalysis, compute_reanalysis
    from app.analysis.reanalysis_targets import list_reanalysis_targets
    from app.db.entities import HighlightCandidate, HighlightEvent, HotspotEvent, SegmentTask, TaskStatus, Transcript
    from app.db.session import get_session
    from app.web.main import app
    from tests.approval_fixtures import seed_automatic_task
    from tests.unit.test_editorial_review import _service

    task_id = seed_automatic_task(pcm_wav, monkeypatch)
    _service(monkeypatch, "reject")
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        targets = list_reanalysis_targets(db, task.session_id)
        tid = db.exec(select(Transcript.id)).one()
    drafts = compute_reanalysis(targets, cancelled=lambda: False)
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        assert commit_reanalysis(db, drafts)["updated"] == 1
    with get_session() as db:
        event = db.get_one(HighlightEvent, task.event_id)
        assert event.review_by == "auto"
        assert db.get_one(HighlightCandidate, task.candidate_id).status == event.review_status == "rejected"
        assert db.get_one(SegmentTask, task_id).stage == TaskStatus.COMPLETED

    with closing(TestClient(app)) as client:
        response = client.post(f"/api/transcripts/{tid}/retranscribe")
    assert response.status_code == 200, response.text
    assert response.json() == {"task_id": task_id, "segment_id": task.segment_id}
    with get_session() as db:
        queued = db.get_one(SegmentTask, task_id)
        assert queued.stage == TaskStatus.QUEUED_FOR_TRANS
        assert queued.candidate_id is None and queued.event_id is None
        assert db.get(Transcript, tid) is None
        assert db.get(HighlightCandidate, task.candidate_id) is None
        assert db.get(HighlightEvent, task.event_id) is None
        assert db.exec(select(HotspotEvent)).one().candidate_id is None


@pytest.mark.parametrize("link", ["owner", "shared", "missing"])
def test_retranscribe_cross_segment_peak_at_boundary(temp_db: None, link: str) -> None:
    from contextlib import closing

    from sqlmodel import select

    from app.db.entities import (
        HighlightCandidate,
        HighlightEvent,
        HotspotEvent,
        LiveRoom,
        RawSegment,
        RecordingSession,
        SegmentTask,
        TaskStatus,
        Transcript,
    )
    from app.db.session import get_session
    from app.web.main import app

    peak = datetime.now(UTC)
    start, end = peak - timedelta(seconds=30), peak + timedelta(seconds=30)
    with get_session() as db:
        db.add(LiveRoom(id=1, input_url="test"))
        db.flush()
        db.add(RecordingSession(id=1, room_id=1))
        db.flush()
        left = RawSegment(session_id=1, seq=1, file_path="left.ts", start_ts=start, end_ts=peak)
        right = RawSegment(session_id=1, seq=2, file_path="right.ts", start_ts=peak, end_ts=end)
        candidate = HighlightCandidate(session_id=1, start_ts=start, peak_ts=peak, end_ts=end, dedup_hash="boundary")
        db.add_all([left, right, candidate])
        db.flush()
        first = Transcript(segment_id=left.id, final_text="前段")
        second = Transcript(segment_id=right.id, final_text="后段")
        hotspot = HotspotEvent(
            session_id=1, event_key="boundary", start_ts=start, peak_ts=peak, end_ts=end, candidate_id=candidate.id
        )
        db.add_all([first, second, hotspot])
        if link != "missing":
            event = HighlightEvent(session_id=1, segment_id=right.id, candidate_id=candidate.id)
            db.add(event)
            db.flush()
            if link == "shared":
                db.add(
                    SegmentTask(
                        session_id=1,
                        segment_id=left.id,
                        stage=TaskStatus.COMPLETED,
                        candidate_id=candidate.id,
                        event_id=event.id,
                    )
                )

    with closing(TestClient(app)) as client:
        blocked = client.post(f"/api/transcripts/{first.id}/retranscribe")
        assert blocked.status_code == 409
        assert ("缺少审核事件" if link == "missing" else "峰值不在本段") in blocked.json()["detail"]
        with get_session() as db:
            assert db.get_one(HotspotEvent, hotspot.id).candidate_id == candidate.id
            assert db.get_one(Transcript, second.id).final_text == "后段"
        result = client.post(f"/api/transcripts/{second.id}/retranscribe")
    with get_session() as db:
        assert db.get_one(Transcript, first.id).final_text == "前段"
        if link == "owner":
            assert result.status_code == 200
            assert db.get(Transcript, second.id) is None
            assert db.get_one(HotspotEvent, hotspot.id).candidate_id is None
            assert db.exec(select(SegmentTask)).one().segment_id == right.id
        else:
            assert result.status_code == 409
            assert ("缺少审核事件" if link == "missing" else "其他任务引用") in result.json()["detail"]
            assert db.get_one(Transcript, second.id).final_text == "后段"
            assert db.get_one(HotspotEvent, hotspot.id).candidate_id == candidate.id


@pytest.mark.parametrize(
    "state",
    [
        "pending",
        "rejected_manual",
        "rejected_history",
        "rejected_feedback",
        "rejected_candidate_only",
        "rejected_event_only",
        "claimed",
        "draft",
        "history",
        "approved",
        "returned",
        "editor",
        "clip",
        "cross",
        "damaged",
        "narrative",
        "chapter",
        "ordered",
    ],
)
def test_retranscribe_checks_all_candidates_before_removing_any(temp_db: None, state: str) -> None:
    from sqlmodel import select

    from app.analysis.topic_cluster import reorder_topic_events
    from app.clipping import narrative
    from app.clipping.approved_sources import record_automatic_return
    from app.db.entities import (
        FinalClip,
        HighlightCandidate,
        HighlightEvent,
        HighlightTopic,
        HotspotEvent,
        LiveRoom,
        RawSegment,
        RecordingSession,
        SegmentTask,
        ThresholdFeedback,
        Topic,
        Transcript,
    )
    from app.db.session import get_session
    from app.web.main import app
    from app.web.services.review_workflow import claim_event, push_history, save_draft

    now = datetime.now(UTC)
    end = now + timedelta(seconds=30)
    with get_session() as db:
        db.add(LiveRoom(id=2, input_url="test"))
        db.flush()
        db.add(RecordingSession(id=2, room_id=2))
        db.flush()
        segment = RawSegment(session_id=2, seq=1, file_path="segment.ts", start_ts=now, end_ts=end)
        db.add(segment)
        db.flush()
        transcript = Transcript(segment_id=segment.id, final_text="保留原文")
        db.add(transcript)
        for i in range(2):
            candidate = HighlightCandidate(session_id=2, start_ts=now, end_ts=end, peak_ts=now, dedup_hash=f"peak-{i}")
            db.add(candidate)
            db.flush()
            event = HighlightEvent(candidate_id=candidate.id, session_id=2, segment_id=segment.id)
            db.add(event)
            db.flush()
            if i == 0:
                task = SegmentTask(
                    session_id=2,
                    segment_id=segment.id,
                    stage="awaiting_review",
                    event_id=event.id,
                    candidate_id=candidate.id,
                )
                db.add(task)
        if state.startswith("rejected_"):
            if state != "rejected_event_only":
                candidate.status = "rejected"
            if state != "rejected_candidate_only":
                event.review_status = "rejected"
            if state == "rejected_manual":
                event.review_by = "alice"
            elif state == "rejected_history":
                push_history(db, event, candidate, action="submit_review", actor="alice")
            elif state == "rejected_feedback":
                db.add(
                    ThresholdFeedback(
                        room_id=2, candidate_id=candidate.id, action="rejected", old_threshold=0.6, highlight_score=0.7
                    )
                )
        elif state == "claimed":
            claim_event(event, "alice", "admin")
        elif state == "draft":
            save_draft(event, "alice", {"decision": None, "reason": "保留"})
        elif state == "history":
            push_history(db, event, candidate, action="adjust_boundary", actor="alice")
        elif state == "approved":
            event.review_status = "approved_solo"
        elif state == "returned":
            record_automatic_return(db, candidate, release_snapshot=True)
        elif state == "editor":
            candidate.dedup_hash = "library:5:editor:selection:0"
        elif state == "clip":
            db.add(FinalClip(candidate_id=candidate.id, file_path="published.mp4", status="published"))
        elif state == "cross":
            event.segment_id = 999
        elif state == "damaged":
            event.features_json = "{"
        elif state == "narrative":
            cid = candidate.id
            draft = narrative.read_draft(db, 2, cid)
            saved = narrative.save_draft(db, 2, cid, draft)
        elif state in {"chapter", "ordered"}:
            topic = Topic(session_id=2, title="自动主题")
            db.add(topic)
            db.flush()
            topic_id, edited = topic.id, event.id
            db.add(HighlightTopic(topic_id=topic_id, event_id=edited))
            if state == "ordered":
                db.add(HighlightTopic(topic_id=topic_id, event_id=task.event_id))
        db.add(
            HotspotEvent(
                event_key="second", session_id=2, start_ts=now, peak_ts=now, end_ts=end, candidate_id=candidate.id
            )
        )
        tid, original = transcript.id, task.event_id

    if state == "chapter":
        assert reorder_topic_events(topic_id, [edited], {str(edited): "人工章节"})
    elif state == "ordered":
        assert reorder_topic_events(topic_id, [edited, original])
    with TestClient(app) as client:
        response = client.post(f"/api/transcripts/{tid}/retranscribe")
    with get_session() as db:
        if state == "pending":
            assert response.status_code == 200
            assert db.exec(select(HighlightEvent)).all() == []
            assert db.exec(select(HighlightCandidate)).all() == []
            assert db.exec(select(HotspotEvent)).one().candidate_id is None
        else:
            assert response.status_code == 409
            assert db.get_one(Transcript, tid).final_text == "保留原文"
            assert db.exec(select(SegmentTask)).one().event_id == original
            assert len(db.exec(select(HighlightEvent)).all()) == len(db.exec(select(HighlightCandidate)).all()) == 2
            assert db.exec(select(HotspotEvent)).one().candidate_id is not None
            if state == "narrative":
                assert narrative.read_draft(db, 2, cid) == saved
            elif state == "chapter":
                assert db.exec(select(HighlightTopic)).one().chapter_title == "人工章节"
            elif state == "ordered":
                links = db.exec(select(HighlightTopic).order_by(HighlightTopic.sort_order)).all()
                assert [link.event_id for link in links] == [edited, original]


def test_retranscribe_api_preserves_manually_reviewed_assets(temp_db: None) -> None:
    """存在人工审核时接口应返回冲突，且不修改任何数据。"""
    from datetime import UTC, datetime, timedelta

    from app.db.entities import HighlightCandidate, HighlightEvent, RawSegment, SegmentTask, TaskStatus, Transcript
    from app.db.session import get_session
    from app.web.main import app

    now = datetime.now(UTC)
    with get_session() as db:
        segment = RawSegment(session_id=3, seq=1, file_path="segment.ts")
        db.add(segment)
        db.flush()
        transcript = Transcript(segment_id=segment.id, final_text="旧转写")
        candidate = HighlightCandidate(
            session_id=3,
            peak_ts=now,
            start_ts=now,
            end_ts=now + timedelta(seconds=30),
            dedup_hash="manual-retranscribe-test",
        )
        db.add(candidate)
        db.flush()
        event = HighlightEvent(candidate_id=candidate.id, session_id=3, review_by="operator")
        db.add(event)
        db.flush()
        task = SegmentTask(
            segment_id=segment.id,
            session_id=3,
            stage=TaskStatus.AWAITING_REVIEW,
            candidate_id=candidate.id,
            event_id=event.id,
            pipeline_key=f"pipeline:{segment.id}",
        )
        db.add(transcript)
        db.add(task)
        db.flush()
        transcript_id = transcript.id
        candidate_id = candidate.id
        event_id = event.id

    with TestClient(app) as client:
        response = client.post(f"/api/transcripts/{transcript_id}/retranscribe")

    assert response.status_code == 409
    assert "人工审核" in response.json()["detail"]
    with get_session() as db:
        assert db.get(Transcript, transcript_id) is not None
        assert db.get(HighlightCandidate, candidate_id) is not None
        assert db.get(HighlightEvent, event_id) is not None


def test_browser_uses_react_login_without_native_basic_challenge(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """同源浏览器请求使用 React 登录框，显式客户端仍收到 Basic challenge。"""
    from app.web import main

    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "fixture-password")
    with TestClient(main.app) as client:
        browser = client.get("/api/dashboard", headers={"Sec-Fetch-Site": "same-origin"})
        assert browser.status_code == 401
        assert "www-authenticate" not in browser.headers
        api = client.get("/api/dashboard")
        assert api.status_code == 401 and api.headers["www-authenticate"] == "Basic"
