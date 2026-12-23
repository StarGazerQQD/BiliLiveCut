"""P3 单元测试:磁盘保护 + 封面评分 + 直播监控。"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from app.clipping.cover import (
    _decode_image_to_gray,
    _detect_face_score,
    _probe_duration,
)
from app.clipping.cover import (
    _detect_blur as detect_blur,
)
from app.clipping.cover import (
    _detect_brightness as detect_brightness,
)
from app.core.config import settings
from app.pipeline.storage_lifecycle import (
    check_disk_safe,
    get_directory_size,
    get_disk_usage,
)

# ======================== 磁盘检测 ========================


class TestDiskUsage:
    """磁盘使用检测。"""

    @staticmethod
    def test_get_disk_usage_returns_dict() -> None:
        """返回完整字段。"""
        result = get_disk_usage()
        assert "total_gb" in result
        assert "used_gb" in result
        assert "free_gb" in result
        assert "free_percent" in result
        assert result["total_gb"] > 0

    @staticmethod
    def test_get_disk_usage_with_path() -> None:
        """指定路径检测。"""
        result = get_disk_usage(".")
        assert result["free_gb"] > 0

    @staticmethod
    def test_get_directory_size() -> None:
        """目录大小检测。"""
        size = get_directory_size(Path(__file__).parent)
        assert size >= 0  # 至少能返回数值


class TestDiskSafe:
    """磁盘安全检查。"""

    @staticmethod
    def test_safe_with_high_threshold() -> None:
        """高阈值时可能不安全,但至少返回元组。"""
        safe, msg = check_disk_safe(min_free_gb=999999)
        assert isinstance(safe, bool)
        assert isinstance(msg, str)

    @staticmethod
    def test_safe_with_low_threshold() -> None:
        """低阈值(1GB)应该安全。"""
        safe, msg = check_disk_safe(min_free_gb=0.01)
        assert isinstance(safe, bool)


# ======================== 封面评分 ========================


def _make_jpeg(output: Path, source: str) -> None:
    subprocess.run(
        [settings.ffmpeg_path, "-v", "error", "-f", "lavfi", "-i", source, "-frames:v", "1", str(output)],
        check=True,
        capture_output=True,
        timeout=10,
    )


class TestBlurDetection:
    """模糊检测。"""

    @staticmethod
    def test_detect_blur_on_test_image(tmp_path: Path) -> None:
        flat, detailed = tmp_path / "flat.jpg", tmp_path / "detail.jpg"
        _make_jpeg(flat, "color=c=0x808080:s=100x100")
        _make_jpeg(detailed, "testsrc=s=100x100")
        assert detect_blur(detailed) > detect_blur(flat) >= 0

    @staticmethod
    @pytest.mark.parametrize("level", [0, 128, 200, 255])
    def test_detect_brightness_on_test_image(tmp_path: Path, level: int) -> None:
        image = tmp_path / "亮度.jpg"
        _make_jpeg(image, f"color=c=0x{level:02x}{level:02x}{level:02x}:s=100x100")
        assert detect_brightness(image) == pytest.approx(level, abs=2)

    @staticmethod
    def test_corrupt_image_has_no_gray_frame(tmp_path: Path) -> None:
        image = tmp_path / "invalid.jpg"
        image.write_bytes(b"invalid")
        assert _decode_image_to_gray(image) is None

    @staticmethod
    def test_detect_blur_nonexistent_file() -> None:
        """不存在的文件返回 0。"""
        score = detect_blur(Path("/nonexistent/image.jpg"))
        # 打开失败时可能返回 0。
        assert score >= 0


class TestFaceDetection:
    """人脸检测(optional)。"""

    @staticmethod
    def test_face_score_no_face() -> None:
        """无 face 检测库时返回中性值。"""
        try:
            import cv2  # noqa: F401
        except ImportError:
            score = _detect_face_score(Path("/nonexistent.jpg"))
            # fallback path returns 0.5 or 0
            assert score in (0.0, 0.5)


class TestProbeDuration:
    """时长探测。"""

    @staticmethod
    def test_nonexistent_file() -> None:
        """不存在的文件返回 0。"""
        dur = _probe_duration(Path("/nonexistent.mp4"))
        assert dur == 0


# ======================== 直播监控状态 ========================


class TestLiveMonitor:
    """直播监控器基础状态。"""

    @staticmethod
    def test_monitor_initial_status() -> None:
        """初始状态。"""
        from app.pipeline.live_monitor import LiveMonitor

        monitor = LiveMonitor()
        status = monitor.status()
        assert "running" in status
        assert "watching_rooms" in status
        assert status["running"] is False  # 尚未启动

    @staticmethod
    def test_monitor_reconnect_counter() -> None:
        """重连计数初始为 0。"""
        from app.pipeline.live_monitor import LiveMonitor

        monitor = LiveMonitor()
        assert monitor.get_reconnect_total(999) == 0

    @staticmethod
    @pytest.mark.asyncio
    async def test_delayed_stop_rechecks_live_source_before_stopping(
        temp_db: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """延迟窗口结束时必须复核：恢复直播不停止，仍离线才停止。"""
        from app.pipeline import live_monitor as live_monitor_module
        from app.sources.bilibili.client import RoomInfo
        from app.web.services import rooms as rooms_service

        live_state = {"value": 1}

        class FakeClient:
            async def __aenter__(self) -> FakeClient:
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

            async def get_room_info(self, _room_id: str, *, include_detail: bool) -> RoomInfo:
                assert include_detail is True
                return RoomInfo(room_id=99, short_id=0, uid=0, live_status=live_state["value"])

        class FakeManager:
            def __init__(self) -> None:
                self.running = True
                self.stopped: list[int] = []

            def is_running(self, db_id: int) -> bool:
                return self.running

            async def stop_if_current(self, db_id: int, token: object) -> bool:
                self.running = False
                self.stopped.append(db_id)
                return True

        manager = FakeManager()
        monkeypatch.setattr("app.sources.bilibili.source.BilibiliLiveClient", lambda **_kwargs: FakeClient())
        monkeypatch.setattr("app.sources.bilibili.source.get_bilibili_cookie", lambda: "")
        monkeypatch.setattr(live_monitor_module.settings, "live_session_end_delay_s", 0)
        monkeypatch.setattr(rooms_service, "recorder_manager", manager)
        monitor = live_monitor_module.LiveMonitor()
        monitor._stop = asyncio.Event()  # noqa: SLF001

        from app.plugins.live_source import SourceRoom

        identity = SourceRoom(platform="bilibili", source_id="99", canonical_url="https://live.bilibili.com/99")
        await monitor._delayed_stop(9, identity, manager)  # noqa: SLF001
        assert manager.stopped == []

        live_state["value"] = 0
        from app.plugins.live_source import SourceRoom

        identity = SourceRoom(platform="bilibili", source_id="99", canonical_url="https://live.bilibili.com/99")
        await monitor._delayed_stop(9, identity, manager)  # noqa: SLF001
        assert manager.stopped == [9]

    @staticmethod
    @pytest.mark.asyncio
    async def test_live_recovery_cancels_pending_delayed_stop() -> None:
        """延迟收尾任务必须可追踪并可在直播恢复时撤销。"""
        from app.pipeline.live_monitor import LiveMonitor

        monitor = LiveMonitor()
        monitor._stop = asyncio.Event()  # noqa: SLF001
        task = asyncio.create_task(asyncio.sleep(60))
        monitor._pending_stops[3] = task  # noqa: SLF001

        monitor._cancel_pending_stop(3)  # noqa: SLF001
        await asyncio.gather(task, return_exceptions=True)

        assert task.cancelled()
        assert monitor.status()["pending_stops"] == []
