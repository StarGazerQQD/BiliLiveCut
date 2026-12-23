"""T2.0 主机性能档位与动态资源节流控制面（Performance Governor）回归测试。"""

from __future__ import annotations

import os
import sys
import threading
import time

import psutil
import pytest
from fastapi.testclient import TestClient

from app.accelerators import dispatcher
from app.core.config import Settings
from app.core.process_control import ProcessCancelledError, run_cancellable
from app.core.resource_governor import (
    EncoderCapacityExceeded,
    _DynamicConcurrencyGate,
    acquire_hw_encoder,
    apply_subprocess_priority,
    compute_gpu_throttle_sleep_s,
    current_budget,
    ffmpeg_thread_args,
    recording_activity_scope,
    resolve_budget,
    sync_native_threads,
    throttle_gpu_duty_cycle,
)
from app.core.runtime_settings import settings_scope


def test_profile_budgets_scale_with_host_cores() -> None:
    eco_2 = resolve_budget(Settings(_env_file=None, performance_profile="eco"), cpus=2, recording_active=False)
    assert eco_2.cpu_threads == 1
    assert eco_2.ffmpeg_threads == 1
    assert eco_2.hw_encode_concurrency == 1
    assert eco_2.asr_batch_size == 1
    assert eco_2.gpu_duty_cycle_pct == 60
    assert eco_2.process_priority == "below_normal"
    assert eco_2.prefer_single_pass_variants is False

    eco_16 = resolve_budget(Settings(_env_file=None, performance_profile="eco"), cpus=16, recording_active=False)
    assert eco_16.cpu_threads == 2
    assert eco_16.ffmpeg_threads == 2

    bal_12 = resolve_budget(Settings(_env_file=None, performance_profile="balanced"), cpus=12, recording_active=False)
    assert bal_12.cpu_threads == 6
    assert bal_12.ffmpeg_threads == 6
    assert bal_12.hw_encode_concurrency == 1
    assert bal_12.asr_batch_size == 4
    assert bal_12.gpu_duty_cycle_pct == 85
    assert bal_12.prefer_single_pass_variants is True

    turbo_12 = resolve_budget(Settings(_env_file=None, performance_profile="turbo"), cpus=12, recording_active=False)
    assert turbo_12.cpu_threads == 12
    assert turbo_12.ffmpeg_threads == 12
    assert turbo_12.hw_encode_concurrency == 2
    assert turbo_12.asr_batch_size == 8
    assert turbo_12.gpu_duty_cycle_pct == 100
    assert turbo_12.process_priority == "normal"

    custom = resolve_budget(
        Settings(
            _env_file=None,
            performance_profile="custom",
            performance_max_cpu_threads=5,
            performance_ffmpeg_threads=3,
            performance_hw_encode_concurrency=2,
            performance_asr_batch_size=6,
            performance_gpu_duty_cycle_pct=70,
            performance_process_priority="idle",
        ),
        cpus=16,
        recording_active=True,
    )
    assert custom.effective_profile == "custom"
    assert custom.recording_backoff_active is False
    assert custom.cpu_threads == 5
    assert custom.ffmpeg_threads == 3
    assert custom.hw_encode_concurrency == 2
    assert custom.asr_batch_size == 6
    assert custom.gpu_duty_cycle_pct == 70
    assert custom.process_priority == "idle"
    assert ffmpeg_thread_args(custom) == ["-threads", "3"]
    assert ffmpeg_thread_args(turbo_12, streams=3) == ["-threads", "4"]
    assert ffmpeg_thread_args(turbo_12, streams=12) == ["-threads", "1"]
    assert ffmpeg_thread_args(eco_2, streams=3) == ["-threads", "1"]


def test_auto_eco_backoff_during_active_recording_and_restore(temp_db: None) -> None:
    from app.core.configuration import ConfigurationChange, save_configuration

    host = max(1, os.cpu_count() or 1)
    save_configuration(
        ConfigurationChange(
            values={
                "performance_profile": "turbo",
                "performance_auto_eco_on_recording": True,
            }
        )
    )
    before = current_budget()
    assert before.effective_profile == "turbo"
    assert before.recording_backoff_active is False
    assert dispatcher.get_native_max_threads() == host

    with recording_activity_scope():
        during = current_budget()
        assert during.configured_profile == "turbo"
        assert during.effective_profile == "eco"
        assert during.recording_active is True
        assert during.recording_backoff_active is True
        assert during.cpu_threads == (1 if host <= 4 else 2)
        assert dispatcher.get_native_max_threads() == during.cpu_threads

    restored = current_budget()
    assert restored.effective_profile == "turbo"
    assert restored.recording_backoff_active is False
    assert dispatcher.get_native_max_threads() == host

    # 真实录制边界快照同样自动触发后台避让，且录制上下文自身跳过子进程降级。
    with settings_scope(fresh=True, boundary="recording"):
        in_rec = current_budget()
        assert in_rec.effective_profile == "eco"
        assert in_rec.recording_backoff_active is True
        assert apply_subprocess_priority(os.getpid(), "idle") is False

    after_rec = current_budget()
    assert after_rec.effective_profile == "turbo"
    sync_native_threads(resolve_budget(Settings(_env_file=None)))


def test_runtime_web_configuration_hot_switches_governor_and_endpoint(temp_db: None) -> None:
    from app.web.main import app

    client = TestClient(app)
    res_eco = client.patch(
        "/api/settings/configuration",
        json={"values": {"performance_profile": "eco"}},
    )
    assert res_eco.status_code == 200, res_eco.text

    status_eco = client.get("/api/settings/performance")
    assert status_eco.status_code == 200, status_eco.text
    payload_eco = status_eco.json()
    assert payload_eco["effective_profile"] == "eco"
    assert payload_eco["cpu_threads"] <= 2
    assert payload_eco["native_max_threads"] == payload_eco["cpu_threads"]
    assert payload_eco["asr_batch_size"] == 1
    assert payload_eco["gpu_duty_cycle_pct"] == 60

    res_custom = client.patch(
        "/api/settings/configuration",
        json={
            "values": {
                "performance_profile": "custom",
                "performance_max_cpu_threads": 1,
                "performance_ffmpeg_threads": 2,
                "performance_hw_encode_concurrency": 2,
                "performance_asr_batch_size": 3,
                "performance_gpu_duty_cycle_pct": 75,
                "performance_process_priority": "below_normal",
            }
        },
    )
    assert res_custom.status_code == 200, res_custom.text

    payload_custom = client.get("/api/settings/performance").json()
    assert payload_custom["effective_profile"] == "custom"
    assert payload_custom["cpu_threads"] == 1
    assert payload_custom["native_max_threads"] == 1
    assert payload_custom["hw_encode_concurrency"] == 2
    assert payload_custom["asr_batch_size"] == 3
    assert payload_custom["gpu_duty_cycle_pct"] == 75

    # Reset back to defaults
    client.patch(
        "/api/settings/configuration",
        json={
            "reset": [
                "performance_profile",
                "performance_max_cpu_threads",
                "performance_ffmpeg_threads",
                "performance_hw_encode_concurrency",
                "performance_asr_batch_size",
                "performance_gpu_duty_cycle_pct",
                "performance_process_priority",
            ]
        },
    )


def test_two_dual_outputs_wait_atomically_and_recheck_shrinking_budget() -> None:
    gate = _DynamicConcurrencyGate()
    waiting = threading.Event()
    rejected = threading.Event()
    limit = 3

    def current_limit() -> int:
        waiting.set()
        return limit

    def contender() -> None:
        try:
            with gate.acquire(current_limit, slots=2):
                pytest.fail("不可超额占用编码器")
        except EncoderCapacityExceeded:
            rejected.set()

    with gate.acquire(lambda: 3, slots=2):
        thread = threading.Thread(target=contender)
        thread.start()
        assert waiting.wait(2) and gate.in_use == 2
        limit = 1
        gate.notify_budget_change()
        thread.join(2)
        assert rejected.is_set() and gate.in_use == 2
    assert gate.in_use == 0
    with gate.acquire(lambda: 2, slots=2):
        assert gate.in_use == 2


def test_dynamic_hw_encoder_concurrency_gate_and_cancellation(temp_db: None) -> None:
    from app.core.configuration import ConfigurationChange, save_configuration

    save_configuration(
        ConfigurationChange(
            values={
                "performance_profile": "custom",
                "performance_hw_encode_concurrency": 1,
            }
        )
    )
    entered_second = threading.Event()
    release_second = threading.Event()

    def worker() -> None:
        with acquire_hw_encoder(poll_interval_s=0.02):
            entered_second.set()
            release_second.wait(timeout=2.0)

    with acquire_hw_encoder(poll_interval_s=0.02):
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        time.sleep(0.08)
        assert not entered_second.is_set()

        # 取消检查应立即中断阻塞等待
        with pytest.raises(ProcessCancelledError):
            with acquire_hw_encoder(cancel_check=lambda: True, poll_interval_s=0.01):
                pass

        # 运行期动态扩容并发上限至 2，无需释放第 1 路即可唤醒第 2 路
        save_configuration(
            ConfigurationChange(
                values={
                    "performance_profile": "custom",
                    "performance_hw_encode_concurrency": 2,
                }
            )
        )
        assert entered_second.wait(timeout=1.5)

    release_second.set()
    t.join(timeout=2.0)


def test_gpu_duty_cycle_micro_sleep_and_cancellation() -> None:
    turbo = resolve_budget(Settings(_env_file=None, performance_profile="turbo"), cpus=8, recording_active=False)
    assert compute_gpu_throttle_sleep_s(0.5, turbo) == 0.0
    assert throttle_gpu_duty_cycle(0.5, budget=turbo) == 0.0

    half_duty = resolve_budget(
        Settings(_env_file=None, performance_profile="custom", performance_gpu_duty_cycle_pct=50),
        cpus=8,
        recording_active=False,
    )
    assert compute_gpu_throttle_sleep_s(0.08, half_duty) == pytest.approx(0.08, rel=1e-3)
    assert compute_gpu_throttle_sleep_s(10.0, half_duty, max_sleep_s=0.25) == 0.25

    slept = throttle_gpu_duty_cycle(0.06, budget=half_duty)
    assert slept >= 0.045

    aborted = throttle_gpu_duty_cycle(1.5, budget=half_duty, cancel_check=lambda: True)
    assert aborted < 0.05


def test_run_cancellable_applies_below_normal_priority_to_background_subprocess(temp_db: None) -> None:
    from app.core.configuration import ConfigurationChange, save_configuration

    save_configuration(ConfigurationChange(values={"performance_profile": "eco"}))
    completed = run_cancellable(
        [sys.executable, "-c", "import os, psutil; print(psutil.Process(os.getpid()).nice())"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    reported_nice = int(completed.stdout.strip())
    if sys.platform == "win32":
        assert reported_nice == psutil.BELOW_NORMAL_PRIORITY_CLASS
    else:
        assert reported_nice >= 10
