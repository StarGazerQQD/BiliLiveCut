"""真实 spawn 进程监管回归；模型边界使用确定性替身，无下载及 GPU 依赖。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from multiprocessing import Pipe
from multiprocessing.connection import Connection
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import psutil
import pytest

from app.analysis.transcription.process_pool import (
    _PCM_FRAME_BYTES,
    ASRProcessExitError,
    ASRProcessPool,
    ASRShutdownError,
    ASRTimeoutError,
    RemoteASRError,
    _read_pcm,
)
from app.core.config import settings
from app.core.runtime_settings import effective_settings
from app.pipeline.lease import LeaseLostError

if TYPE_CHECKING:
    from app.analysis.transcription.process_pool import _Slot
    from app.pipeline.lease import TaskLease


def sdk_process(connection: Connection) -> None:
    """模拟外部同步 SDK，协议和 OS 生命周期由真实生产监管器执行。"""
    while True:
        try:
            request = json.loads(connection.recv_bytes())
        except EOFError:
            return
        if request.get("operation") == "shutdown":
            return
        context = request["context"]
        mode = context.get("mode", "success")
        pid_file = context.get("pid_file")
        if pid_file:
            Path(pid_file).write_text(str(os.getpid()))

        def send(kind: str, request_id: str = request["request_id"], **kwargs: object) -> None:
            connection.send_bytes(json.dumps({"kind": kind, "request_id": request_id, **kwargs}).encode())

        if mode in {"before_pcm", "after_first_frame", "wrong_offset"}:
            if mode == "wrong_offset":
                send("ready_for_pcm", offset=1, size=256 * 1024)
                connection.recv_bytes()
            elif mode == "after_first_frame":
                send("ready_for_pcm", offset=0, size=256 * 1024)
                assert connection.recv_bytes() == b"\xff" * (256 * 1024)
            # 反向控制消息大于管道容量，验证父进程没有等待下一帧写完才读错误。
            send("progress", stage="audio_validated", models=[{"model_id": "x" * (512 * 1024)}])
            send("error", error="invalid device", retryable=False, models=[])
            continue
        if mode == "model_status":
            models = [{"model_id": "example-model", "active_users": 1}]
            send("progress", stage="inference_call", models=models)
            while not Path(context["release_file"]).exists():
                time.sleep(0.02)
            send("result", result={"text": "ok"}, pid=os.getpid(), models=models)
            continue
        if mode == "descendant":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
            Path(context["child_pid_file"]).write_text(str(child.pid))
        if mode in {"call", "iterator", "descendant"}:
            send("progress", stage="result_iteration" if mode == "iterator" else "inference_call", models=[])
            while True:
                time.sleep(0.1)
        if mode == "error":
            send("error", error="ValueError: model invalid\nOriginal model traceback", models=[])
        elif mode == "crash":
            os._exit(19)
        elif mode == "device_failure":
            if not request["device_failures"]:
                send(
                    "device_failure",
                    failure={
                        "backend": "torch",
                        "device": "cuda:0",
                        "build": "2.13.0+cu126",
                        "code": "unsupported_kernel",
                        "message": "no kernel image",
                    },
                )
            send("error", error="all enabled devices blocked", retryable=False, models=[])
        elif mode == "invalid_retryable":
            send("error", error="bad protocol", retryable="false", models=[])
        elif mode == "invalid_reusable":
            send("error", error="bad protocol", reusable="true", models=[])
        elif mode == "invalid_models":
            send("error", error="bad protocol", reusable=True, models=[None])
        elif mode == "request_error":
            send("error", error="ASREmptyOutput", retryable=True, reusable=True, models=[{"active_users": 1}])
        elif mode == "inspect_failures":
            send("result", result={"failures": request["device_failures"]}, pid=os.getpid(), models=[])
        elif mode == "diagnostic":
            send(
                "diagnostic",
                level="WARNING",
                origin="fake_sdk:infer:42",
                message="model fallback at https://example.com/model?token=private-token",
            )
            send(
                "progress",
                stage="fallback_completed",
                details={"primary_backend": "funasr-nano", "fallback_backend": "whisper"},
                models=[],
            )
            send("result", result={"text": "ok"}, pid=os.getpid(), models=[])
        elif mode == "wrong_request":
            connection.send_bytes(json.dumps({"kind": "result", "request_id": "stale"}).encode())
        else:
            send("result", result={"text": "ok"}, pid=os.getpid(), models=[])


def cpu_torch_child(connection: Connection) -> None:
    """模拟 CPU 构建的外部设备边界，保留子进程处理音频的完整路径。"""
    import torch

    from app.analysis.transcription.process_pool import _asr_child

    torch.version.cuda = None
    if pid_log := os.environ.get("BLC_TEST_CHILD_PIDS"):
        with Path(pid_log).open("a", encoding="ascii") as stream:
            stream.write(f"{os.getpid()}\n")
    _asr_child(connection)


def request(**context: object) -> dict[str, object]:
    return {"settings": effective_settings().model_dump(mode="json"), "context": context}


def no_cancel() -> None:
    pass


def _pcm_request(mode: str) -> dict[str, object]:
    samples = 2 * 1024 * 1024
    return {
        **request(mode=mode),
        "pcm16": b"\xff\xff" * samples,
        "audio_path": "memory.wav",
        "audio_evidence": {
            "sample_count": samples,
            "sample_rate": 16000,
            "duration_s": samples / 16000,
            "rms": 1 / 32768,
            "peak": 1 / 32768,
        },
    }


def test_pcm_reader_streams_all_int16_values_and_one_final_sample() -> None:
    from app.accelerators.dispatcher import pcm16_float32
    from app.accelerators.python_fallback import speedups_round2
    from app.analysis.transcription.audio_normalization import _pcm16_evidence

    raw = np.arange(-32768, 32768, dtype="<i2").tobytes() * 2 + b"\x00\x80"
    assert pcm16_float32(raw) == speedups_round2.pcm16_float32(raw)
    with pytest.raises(ValueError, match="帧长度"):
        pcm16_float32(raw[:-1])
    evidence = _pcm16_evidence(raw)
    offsets: list[tuple[int, int]] = []

    def ready(kind: str, *, offset: int, size: int) -> None:
        assert kind == "ready_for_pcm"
        offsets.append((offset, size))

    def send(writer: Connection) -> None:
        with writer:
            writer.send_bytes(raw[:_PCM_FRAME_BYTES])
            writer.send_bytes(raw[_PCM_FRAME_BYTES:])

    reader, writer = Pipe(duplex=False)
    with ThreadPoolExecutor(max_workers=1) as pool, reader:
        future = pool.submit(send, writer)
        buf = _read_pcm(reader, {"audio_evidence": vars(evidence), "audio_path": "test.wav"}, ready)
        future.result()
    assert offsets == [(0, _PCM_FRAME_BYTES), (_PCM_FRAME_BYTES, 2)]
    assert buf.evidence == evidence and buf.source_path == "test.wav"
    assert buf.samples.dtype == np.float32 and buf.samples.flags.c_contiguous and not buf.samples.flags.writeable
    np.testing.assert_array_equal(buf.samples, np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768)


def test_short_frame_with_excessive_declared_count_fails_without_preallocation() -> None:
    reader, writer = Pipe(duplex=False)
    with reader, writer:
        writer.send_bytes(b"\x00\x00")
        with pytest.raises(ValueError, match="帧不完整"):
            _read_pcm(
                reader,
                {
                    "audio_path": "test.wav",
                    "audio_evidence": {
                        "sample_rate": 16000,
                        "sample_count": 2**62,
                        "duration_s": 1,
                        "rms": 0,
                        "peak": 0,
                    },
                },
                lambda *args, **kwargs: None,
            )


@pytest.mark.parametrize("mode", ["before_pcm", "after_first_frame"])
def test_pcm_pipe_propagates_permanent_error_under_backpressure(mode: str) -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        with pytest.raises(RemoteASRError, match="invalid device") as error:
            pool.execute(_pcm_request(mode), timeout_s=15, check_cancelled=no_cancel)
        assert not error.value.retryable
        assert pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)["result"]["text"] == "ok"
    finally:
        pool.shutdown(0)


def test_pcm_pipe_rejects_request_for_wrong_offset() -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        with pytest.raises(RuntimeError, match="ASR IPC failed") as error:
            pool.execute(_pcm_request("wrong_offset"), timeout_s=15, check_cancelled=no_cancel)
        assert isinstance(error.value.__cause__, ValueError)
        assert "PCM" in str(error.value.__cause__)
    finally:
        pool.shutdown(0)


def test_real_child_rejects_invalid_pcm_checkpoint_before_audio_transfer() -> None:
    pool = ASRProcessPool()
    try:
        invalid = {**_pcm_request("checkpoint"), "checkpoint_enabled": True, "remote_chunks": [{"index": -1}]}
        with pytest.raises(RemoteASRError, match="RemoteChunk"):
            pool.execute(invalid, timeout_s=30, check_cancelled=no_cancel)
        worker = pool._slots[0].process
        assert worker.is_alive() and not any(pool._roles.values())
        valid = pool.execute(_pcm_request("speech"), timeout_s=30, check_cancelled=no_cancel)
        assert valid["pid"] == worker.pid
        assert valid["result"]["result_type"] == "no_speech"
    finally:
        pool.shutdown(0)


def test_real_sdk_process_crash_has_distinct_recovery_error() -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        with pytest.raises(ASRProcessExitError, match="ASR child"):
            pool.execute(request(mode="crash"), timeout_s=15, check_cancelled=no_cancel)
        assert all(value == 0 for value in pool._roles.values())
        assert all(not slot.process.is_alive() for slot in pool._slots)
    finally:
        pool.shutdown(0)


def semaphore_process(connection: Connection) -> None:
    """模拟模型库持有的命名信号量，正常退出必须执行 multiprocessing finalizer。"""
    import multiprocessing

    resource = multiprocessing.get_context("spawn").Semaphore()
    resource.acquire()
    sdk_process(connection)


def test_idle_shutdown_releases_named_semaphore_without_resource_tracker_warning(tmp_path: Path) -> None:
    script = """
from app.analysis.transcription.process_pool import ASRProcessPool
from tests.unit.test_asr_process_pool import semaphore_process, request, no_cancel
pool = ASRProcessPool(semaphore_process)
pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
process = pool._slots[0].process
pool.shutdown(0)
assert process.exitcode == 0, process.exitcode
print('SEMAPHORE_RELEASED')
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "SEMAPHORE_RELEASED" in result.stdout
    assert "resource_tracker" not in result.stderr


def sdk_never_reads(connection: Connection) -> None:
    """启动握手由生产入口完成，然后模拟 SDK 在接收前卡住。"""
    time.sleep(300)


def test_ipc_thread_start_failure_reaps_model_process(monkeypatch: pytest.MonkeyPatch) -> None:
    original = threading.Thread.start
    pids: list[int] = []
    pool = ASRProcessPool(sdk_never_reads)

    def fail_ipc(thread: threading.Thread) -> None:
        if thread.name.startswith("asr-ipc-"):
            pids.append(int(thread.name.removeprefix("asr-ipc-")))
            raise RuntimeError("cannot start IPC thread")
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_ipc)
    try:
        with pytest.raises(RuntimeError, match="cannot start IPC thread"):
            pool.execute(request(), timeout_s=3, check_cancelled=no_cancel)
        assert pids and all(not psutil.pid_exists(pid) for pid in pids)
        assert pool._slots == [] and not pool._roles
    finally:
        pool.shutdown(0)


def sdk_partial_frame(connection: Connection) -> None:
    """POSIX 流管道只交付消息长度，模拟在整帧接收中挂死。"""
    import struct

    connection.recv_bytes()
    os.write(connection.fileno(), struct.pack("!i", 4096))
    time.sleep(300)


@pytest.mark.parametrize("cancel", [False, True])
def test_ipc_backpressure_cannot_block_supervision(cancel: bool) -> None:
    pool = ASRProcessPool(sdk_never_reads)
    cancelled = threading.Event()

    def check() -> None:
        if cancelled.is_set():
            raise LeaseLostError("cancelled blocked IPC")

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            running = executor.submit(
                pool.execute, request(large_prompt="x" * (4 * 1024 * 1024)), timeout_s=3, check_cancelled=check
            )
            time.sleep(1)
            if cancel:
                cancelled.set()
            with pytest.raises(LeaseLostError if cancel else ASRTimeoutError):
                running.result(timeout=12)
        assert pool._slots == [] and all(value == 0 for value in pool._roles.values())
    finally:
        pool.shutdown(0)


def test_partial_ipc_frame_cannot_block_supervision() -> None:
    # Windows 消息管道不暴露可写文件描述符；同平台用不读大请求验证无限等待边界。
    if os.name == "nt":
        target = sdk_never_reads
        payload = request(large_prompt="x" * (4 * 1024 * 1024))
    else:
        target = sdk_partial_frame
        payload = request()
    pool = ASRProcessPool(target)
    try:
        with pytest.raises(ASRTimeoutError):
            pool.execute(payload, timeout_s=3, check_cancelled=no_cancel)
        assert pool._slots == []
    finally:
        pool.shutdown(0)


def test_child_diagnostic_reaches_parent_with_context_and_redaction() -> None:
    from loguru import logger

    messages: list[tuple[str, str]] = []
    sink = logger.add(lambda message: messages.append((message.record["level"].name, str(message))))
    pool = ASRProcessPool(sdk_process)
    try:
        pool.execute(
            request(mode="diagnostic", task_id=159, lease_token="lease-a"), timeout_s=15, check_cancelled=no_cancel
        )
    finally:
        pool.shutdown(0)
        logger.remove(sink)
    report = "\n".join(message for _, message in messages)
    assert "asr_diagnostic" in report and "159" in report
    assert "lease_token" not in report and "lease-a" not in report
    assert any(level == "WARNING" and "asr_diagnostic" in message for level, message in messages)
    assert any(level == "INFO" and "fallback_completed" in message for level, message in messages)
    assert "fake_sdk:infer:42" in report and "private-token" not in report


def test_model_status_keeps_lease_private_while_cancellation_can_identify_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.analysis.transcription import process_pool
    from app.web.routers.monitor_router import monitor_router

    app = FastAPI()
    app.include_router(monitor_router)
    release = tmp_path / "release"
    pool = ASRProcessPool(sdk_process)
    monkeypatch.setattr(process_pool, "_pool", pool)
    payload = request(mode="model_status", task_id=159, session_id=27, lease_token="lease-a", release_file=str(release))
    try:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(pool.execute, payload, timeout_s=30, check_cancelled=no_cancel)
            try:
                deadline = time.monotonic() + 15
                while not pool.infos() and not future.done() and time.monotonic() < deadline:
                    time.sleep(0.02)
                response = client.get("/api/monitor/asr-models")
                assert response.status_code == 200
                (model,) = response.json()["models"]
                assert model["task"] == {"task_id": 159, "session_id": 27}
                assert model["model_id"] == "example-model" and model["active_users"] == 1
                assert pool.has_active_task(159, "lease-a")
            finally:
                release.touch()
            future.result(timeout=15)
            (idle,) = client.get("/api/monitor/asr-models").json()["models"]
            assert idle["active_users"] == 0 and idle["task"] == {}
            assert not pool.has_active_task(159, "lease-a")
    finally:
        pool.shutdown(0)


def wait_for_file(path: Path) -> int:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return int(path.read_text())
        time.sleep(0.02)
    raise AssertionError(f"child did not start: {path}")


def test_success_reuses_process_and_shutdown_confirms_exit() -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        first = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        second = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        assert first["pid"] == second["pid"]
        assert psutil.pid_exists(first["pid"])
    finally:
        pool.shutdown(0)
    assert not psutil.pid_exists(first["pid"])


@pytest.mark.parametrize("mode", ["call", "iterator"])
def test_blocked_sdk_times_out_and_replacement_process_works(mode: str) -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        before = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        with pytest.raises(ASRTimeoutError, match="stage="):
            pool.execute(request(mode=mode), timeout_s=0.5, check_cancelled=no_cancel)
        assert not psutil.pid_exists(before["pid"])
        after = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        assert after["pid"] != before["pid"]
    finally:
        pool.shutdown(0)


def test_task_cancel_waits_for_real_process_cleanup_before_retry(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.transcription import process_pool
    from app.db.entities import SegmentTask, TaskStatus
    from app.db.session import get_session
    from app.pipeline import scheduler, task_worker
    from app.pipeline.lease import still_owns_lease
    from app.web.routers.tasks import cancel_task as api_cancel

    pool = ASRProcessPool(sdk_process)
    monkeypatch.setattr(process_pool, "get_process_pool", lambda: pool)
    cleanup_started, allow_cleanup = threading.Event(), threading.Event()
    kill = pool._kill

    def gated_kill(slot: _Slot) -> None:
        cleanup_started.set()
        assert allow_cleanup.wait(15)
        kill(slot)

    def infer(lease: TaskLease) -> None:
        def check() -> None:
            with get_session() as db:
                if not still_owns_lease(db, lease):
                    raise LeaseLostError("cancel requested")

        pool.execute(
            request(mode="call", pid_file=str(tmp_path / "pid"), task_id=lease.task_id, lease_token=lease.lease_token),
            timeout_s=30,
            check_cancelled=check,
        )

    monkeypatch.setattr(pool, "_kill", gated_kill)
    monkeypatch.setattr(scheduler, "run_transcribe", infer)
    with get_session() as db:
        task = SegmentTask(
            segment_id=1,
            session_id=1,
            stage=TaskStatus.TRANSCRIBING,
            claimed_by=scheduler._WORKER_ID,
            lease_token="cancel-proof",
        )
        db.add(task)
        db.flush()
        task_id = task.id
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(scheduler.execute_task, task_id, TaskStatus.TRANSCRIBING, "cancel-proof")
            try:
                pid = wait_for_file(tmp_path / "pid")
                assert api_cancel(task_id)["status"] == TaskStatus.CANCELLING
                assert cleanup_started.wait(5)
                assert psutil.pid_exists(pid)
                assert not task_worker.retry_task(task_id)
                with get_session() as db:
                    task = db.get(SegmentTask, task_id)
                    assert task.completed_at is None and task.lease_token == "cancel-proof"
            finally:
                allow_cleanup.set()
            future.result(timeout=15)
        assert not psutil.pid_exists(pid)
        assert not pool.has_active_task(task_id, "cancel-proof")
        with get_session() as db:
            task = db.get(SegmentTask, task_id)
            assert task.stage == TaskStatus.CANCELLED and task.completed_at is not None
            assert task.lease_token is task.claimed_by is None
        assert task_worker.retry_task(task_id)
        assert pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)["pid"] != pid
    finally:
        allow_cleanup.set()
        pool.shutdown(0)


def test_cleanup_failure_does_not_report_cancelled_or_requeue(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.transcription import process_pool
    from app.db.entities import SegmentTask, TaskStatus
    from app.db.session import get_session
    from app.pipeline import scheduler, stale_recovery, task_worker
    from app.pipeline.lease import still_owns_lease

    pool = ASRProcessPool(sdk_process)
    monkeypatch.setattr(process_pool, "get_process_pool", lambda: pool)
    kill = pool._kill
    cleanup_failed = threading.Event()

    def fail_cleanup(slot: _Slot) -> None:
        cleanup_failed.set()
        raise RuntimeError("injected OS termination failure")

    def infer(lease: TaskLease) -> None:
        def check() -> None:
            with get_session() as db:
                if not still_owns_lease(db, lease):
                    raise LeaseLostError("cancel requested")

        pool.execute(
            request(mode="call", pid_file=str(tmp_path / "pid"), task_id=lease.task_id, lease_token=lease.lease_token),
            timeout_s=30,
            check_cancelled=check,
        )

    monkeypatch.setattr(pool, "_kill", fail_cleanup)
    monkeypatch.setattr(scheduler, "run_transcribe", infer)
    recovery_time = datetime.now(UTC) + timedelta(seconds=settings.stale_timeout_s + 60)
    monkeypatch.setattr(stale_recovery, "now_utc", lambda: recovery_time)
    with get_session() as db:
        task = SegmentTask(
            segment_id=1,
            session_id=1,
            stage=TaskStatus.TRANSCRIBING,
            claimed_by=scheduler._WORKER_ID,
            lease_token="cleanup-failure",
        )
        db.add(task)
        db.flush()
        task_id = task.id
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(scheduler.execute_task, task_id, TaskStatus.TRANSCRIBING, "cleanup-failure")
            try:
                pid = wait_for_file(tmp_path / "pid")
                assert task_worker.cancel_task(task_id)
                assert cleanup_failed.wait(5)
                assert not future.done()
                stale_recovery.recover_stale()
                with get_session() as db:
                    task = db.get(SegmentTask, task_id)
                    assert task.stage == TaskStatus.CANCELLING and task.completed_at is None
                from app.pipeline.lifecycle import execution_active

                assert execution_active(task_id, "cleanup-failure")
                assert any(value > 0 for value in pool._roles.values())
                assert psutil.pid_exists(pid)
                assert not task_worker.retry_task(task_id)
                failed_slot = next(slot for slot in pool._slots if slot.process.pid == pid)
                failed_process = psutil.Process(pid)
            finally:
                with pool._condition:
                    for slot in list(pool._slots):
                        kill(slot)
            future.result(timeout=5)
        # Windows 退出进程的句柄仍可能保留 PID；等待原进程并验证真实退出及 IPC 收尾。
        failed_process.wait(timeout=5)
        assert failed_slot.process.exitcode is not None
        assert not failed_slot.process.is_alive()
        assert failed_slot.connection.closed
        assert failed_slot.io_thread is not None and not failed_slot.io_thread.is_alive()
        assert not pool.has_active_task(task_id, "cleanup-failure")
        assert all(value == 0 for value in pool._roles.values())
        stale_recovery.recover_stale()
        with get_session() as db:
            assert db.get(SegmentTask, task_id).stage == TaskStatus.CANCELLED
    finally:
        monkeypatch.setattr(pool, "_kill", kill)
        pool.shutdown(0)


def test_reset_cannot_replace_pool_with_active_parent_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.analysis.transcription import process_pool

    pool = ASRProcessPool(sdk_process)
    monkeypatch.setattr(process_pool, "_pool", pool)
    with pool.operation({"task_id": 57, "lease_token": "parent-decoding"}):
        with pool._condition:
            pool._closed = True
        with pytest.raises(RuntimeError, match="解码操作"):
            process_pool.reset_process_pool()
        assert process_pool.get_process_pool() is pool
    process_pool.reset_process_pool()
    assert process_pool._pool is None


def test_cancel_confirms_old_process_exit_before_retry(tmp_path: Path) -> None:
    cancelled = threading.Event()
    pool = ASRProcessPool(sdk_process)

    def check() -> None:
        if cancelled.is_set():
            raise LeaseLostError("old lease lost")

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                pool.execute, request(mode="call", pid_file=str(tmp_path / "pid")), timeout_s=30, check_cancelled=check
            )
            pid = wait_for_file(tmp_path / "pid")
            cancelled.set()
            with pytest.raises(LeaseLostError):
                future.result(timeout=15)
        assert not psutil.pid_exists(pid)
        assert pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)["pid"] != pid
    finally:
        pool.shutdown(0)


def test_cancel_while_waiting_does_not_start_another_process(tmp_path: Path) -> None:
    from app.analysis.asr_metrics import get_snapshot

    before = get_snapshot()["timings"].get("pool_wait", {})
    pool = ASRProcessPool(sdk_process)
    cancelled = threading.Event()

    def check() -> None:
        if cancelled.is_set():
            raise LeaseLostError("cancelled before model slot")

    with ThreadPoolExecutor(max_workers=2) as executor:
        active = executor.submit(
            pool.execute,
            request(mode="call", pid_file=str(tmp_path / "active")),
            timeout_s=30,
            check_cancelled=no_cancel,
        )
        wait_for_file(tmp_path / "active")
        waiting = executor.submit(
            pool.execute, request(pid_file=str(tmp_path / "waiting")), timeout_s=30, check_cancelled=check
        )
        cancelled.set()
        with pytest.raises(LeaseLostError):
            waiting.result(timeout=10)
        assert not (tmp_path / "waiting").exists()
        measured = get_snapshot()["timings"]["pool_wait"]
        assert measured["completed"] == before.get("completed", 0) + 1
        assert measured["interrupted"] == before.get("interrupted", 0) + 1
        pool.shutdown(0)
        with pytest.raises(ASRShutdownError):
            active.result(timeout=15)


def test_two_running_tasks_shutdown_reaps_both_and_descendants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "asr_task_max_concurrency", 2)
    for role in ("primary", "auxiliary", "review", "fallback"):
        monkeypatch.setattr(settings, f"asr_{role}_max_concurrency", 2)
    pool = ASRProcessPool(sdk_process)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                pool.execute,
                request(
                    mode="descendant", pid_file=str(tmp_path / f"pid{i}"), child_pid_file=str(tmp_path / f"child{i}")
                ),
                timeout_s=30,
                check_cancelled=no_cancel,
            )
            for i in range(2)
        ]
        pids = [wait_for_file(tmp_path / name) for name in ("pid0", "child0", "pid1", "child1")]
        pool.shutdown(0.2)
        for future in futures:
            with pytest.raises(ASRShutdownError):
                future.result(timeout=15)
    for pid in pids:
        try:
            process = psutil.Process(pid)
            process.wait(timeout=5)
        except psutil.NoSuchProcess:
            pass
        assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE


def test_exception_preserves_diagnostics_and_returns_capacity() -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        before = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        with pytest.raises(RemoteASRError, match="ValueError: model invalid"):
            pool.execute(request(mode="error"), timeout_s=15, check_cancelled=no_cancel)
        assert not psutil.pid_exists(before["pid"])
        after = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        assert after["result"]["text"] == "ok"
        assert after["pid"] != before["pid"]
    finally:
        pool.shutdown(0)


def test_device_failure_survives_worker_exit_and_configuration_change_rechecks(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        with pytest.raises(RemoteASRError) as caught:
            pool.execute(request(mode="device_failure"), timeout_s=15, check_cancelled=no_cancel)
        assert caught.value.retryable is False
        result = pool.execute(request(mode="inspect_failures"), timeout_s=15, check_cancelled=no_cancel)
        assert result["result"]["failures"][0]["code"] == "unsupported_kernel"
        monkeypatch.setattr(settings, "asr_primary_device", "cuda:1")
        changed = pool.execute(request(mode="inspect_failures"), timeout_s=15, check_cancelled=no_cancel)
        assert changed["result"]["failures"] == []
        assert changed["pid"] != result["pid"]
        previous_pid = changed["pid"]
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "different-device")
        changed = pool.execute(request(mode="inspect_failures"), timeout_s=15, check_cancelled=no_cancel)
        assert changed["result"]["failures"] == []
        assert changed["pid"] != previous_pid
    finally:
        pool.shutdown(0)


def test_completed_request_error_releases_roles_and_reuses_worker() -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        first = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        with pytest.raises(RemoteASRError, match="ASREmptyOutput") as caught:
            pool.execute(request(mode="request_error"), timeout_s=15, check_cancelled=no_cancel)
        assert caught.value.retryable and not any(pool._roles.values())
        assert not pool._slots[0].busy and pool._slots[0].models[0]["active_users"] == 0
        next_result = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        assert next_result["pid"] == first["pid"] and next_result["result"]["text"] == "ok"
    finally:
        pool.shutdown(0)


@pytest.mark.parametrize("mode", ["invalid_retryable", "invalid_reusable", "invalid_models"])
def test_invalid_remote_retryability_does_not_change_failure_policy(mode: str) -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        with pytest.raises(ValueError, match="错误协议无效"):
            pool.execute(request(mode=mode), timeout_s=15, check_cancelled=no_cancel)
        assert pool._slots == []
    finally:
        pool.shutdown(0)


def test_wrong_request_result_is_rejected_and_slot_destroyed() -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        first = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        with pytest.raises(RuntimeError, match="stale request"):
            pool.execute(request(mode="wrong_request"), timeout_s=15, check_cancelled=no_cancel)
        assert not psutil.pid_exists(first["pid"])
    finally:
        pool.shutdown(0)


def test_immediate_retry_waits_for_old_task_exit_with_two_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "asr_task_max_concurrency", 2)
    for role in ("primary", "auxiliary", "review", "fallback"):
        monkeypatch.setattr(settings, f"asr_{role}_max_concurrency", 2)
    pool = ASRProcessPool(sdk_process)
    cancelled = threading.Event()

    def check() -> None:
        if cancelled.is_set():
            raise LeaseLostError("cancelled old lease")

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            old = executor.submit(
                pool.execute,
                request(task_id=159, lease="old", mode="call", pid_file=str(tmp_path / "old")),
                timeout_s=30,
                check_cancelled=check,
            )
            pid = wait_for_file(tmp_path / "old")
            new = executor.submit(
                pool.execute,
                request(task_id=159, lease="new", pid_file=str(tmp_path / "new")),
                timeout_s=30,
                check_cancelled=no_cancel,
            )
            time.sleep(0.5)
            assert not (tmp_path / "new").exists()
            cancelled.set()
            result = new.result(timeout=15)
            assert result["pid"] != pid and not psutil.pid_exists(pid)
            with pytest.raises(LeaseLostError):
                old.result(timeout=10)
    finally:
        pool.shutdown(0)


def test_shutdown_reaps_parent_decoder_before_returning(tmp_path: Path) -> None:
    from app.analysis.transcription.audio_normalization import _run_normalization

    pool = ASRProcessPool(sdk_process)
    pid_file = tmp_path / "decoder"

    def decode() -> None:
        with pool.operation({"task_id": 159, "stage": "normalize"}):
            _run_normalization(
                [
                    sys.executable,
                    "-c",
                    "import os,sys,time; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(300)",
                    str(pid_file),
                ],
                pool.check_shutdown,
            )

    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(decode)
        pid = wait_for_file(pid_file)
        decoder = psutil.Process(pid)
        pool.shutdown(0)
        with pytest.raises(ASRShutdownError):
            running.result(timeout=5)
    # Windows 的已退出进程在最后一个句柄关闭前可能仍短暂保留 PID；等待退出句柄验证实际终止。
    decoder.wait(timeout=5)


@pytest.mark.parametrize(("configured", "expires"), [(0, 180), (900, 180), (15, 15)])
def test_recording_eco_retires_resident_worker_at_shorter_timeout(
    monkeypatch: pytest.MonkeyPatch, configured: int, expires: int
) -> None:
    from app.core.resource_governor import recording_activity_scope
    from app.models.configuration import asr_worker_settings

    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_primary_keep_loaded", True)
    monkeypatch.setattr(settings, "asr_model_idle_unload_seconds", configured)
    monkeypatch.setattr(settings, "performance_profile", "turbo")
    monkeypatch.setattr(settings, "performance_auto_eco_on_recording", True)
    pool = ASRProcessPool(sdk_process)
    try:
        pool.execute({"settings": asr_worker_settings(), "context": {}}, timeout_s=15, check_cancelled=no_cancel)
        (slot,) = pool._slots
        slot.last_used = time.monotonic() - 1000
        pool.cleanup_idle()
        assert slot.process.is_alive()
        with recording_activity_scope():
            slot.last_used = time.monotonic() - (expires - 2)
            pool.cleanup_idle()
            assert slot.process.is_alive()
            slot.last_used = time.monotonic() - expires
            pool.cleanup_idle()
            assert not pool._slots and slot.process.exitcode == 0
            pool.cleanup_idle()
    finally:
        pool.shutdown(0)


def test_eco_cleanup_ignores_busy_process_and_counts_from_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models.configuration import asr_worker_settings

    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "performance_profile", "eco")
    release = tmp_path / "release"
    pool = ASRProcessPool(sdk_process)
    payload = {"settings": asr_worker_settings(), "context": {"mode": "model_status", "release_file": str(release)}}
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(pool.execute, payload, timeout_s=30, check_cancelled=no_cancel)
            try:
                deadline = time.monotonic() + 15
                while not pool.infos() and not future.done() and time.monotonic() < deadline:
                    time.sleep(0.02)
                (slot,) = pool._slots
                assert slot.busy and pool.infos()
                slot.last_used = time.monotonic() - 1000
                pool.cleanup_idle()
                assert slot.process.is_alive() and slot.busy
            finally:
                release.touch()
            assert future.result(timeout=15)["pid"] == slot.process.pid
        pool.cleanup_idle()
        assert not slot.busy and slot.process.is_alive()
    finally:
        pool.shutdown(0)


def test_idle_cleanup_reuses_worker_with_unrelated_remote_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models.configuration import asr_worker_settings

    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_remote_timeout_s", 173.0)
    monkeypatch.setattr(settings, "whisper_model", "unselected")
    pool = ASRProcessPool(sdk_process)
    try:
        first = pool.execute(
            {"context": {}, "settings": asr_worker_settings()}, timeout_s=15, check_cancelled=no_cancel
        )
        pool.cleanup_idle()
        monkeypatch.setattr(settings, "asr_remote_timeout_s", 174.0)
        pool.cleanup_idle()
        second = pool.execute(
            {"context": {}, "settings": asr_worker_settings()}, timeout_s=15, check_cancelled=no_cancel
        )
        assert first["pid"] == second["pid"]
    finally:
        pool.shutdown(0)


def test_idle_cleanup_retires_worker_when_remote_route_disappears(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models.configuration import asr_worker_settings

    pool = ASRProcessPool(sdk_process)
    try:
        first = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        monkeypatch.setattr(settings, "asr_primary", "openai_compatible")
        monkeypatch.setattr(settings, "asr_remote_route_id", "absent")
        with pytest.raises(ValueError):
            asr_worker_settings()
        pool.cleanup_idle()
        pool.cleanup_idle()
        assert not psutil.pid_exists(first["pid"])
        monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
        pool.cleanup_idle()
        assert not pool._invalid_idle_config
    finally:
        pool.shutdown(0)


def test_idle_configuration_change_discards_old_process(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = ASRProcessPool(sdk_process)
    try:
        first = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        monkeypatch.setattr(settings, "asr_auxiliary_keep_loaded", not settings.asr_auxiliary_keep_loaded)
        pool.cleanup_idle()
        assert not psutil.pid_exists(first["pid"])
        second = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        assert second["pid"] != first["pid"]
    finally:
        pool.shutdown(0)


@pytest.mark.parametrize(
    ("field", "value", "required"),
    [("worker_gpu_slots", 0, 1), ("worker_vram_budget_mb", 4095, 4096), ("worker_memory_budget_mb", 5631, 5632)],
)
def test_impossible_preload_reports_the_insufficient_resource_before_waiting(
    monkeypatch: pytest.MonkeyPatch, field: str, value: int, required: int
) -> None:
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_primary_device", "cuda:0")
    monkeypatch.setattr(settings, field, value)
    pool = ASRProcessPool(sdk_process)
    checks = 0

    def check() -> None:
        nonlocal checks
        checks += 1
        assert checks == 1

    try:
        with pytest.raises(ValueError, match=rf"{field}={value}.*至少需要 {required}"):
            pool.execute({**request(), "operation": "preload"}, timeout_s=15, check_cancelled=check)
        assert checks == 1
        assert not pool._slots and not pool._starting and not any(pool._roles.values())
    finally:
        pool.shutdown(0)


def test_lower_budget_allows_reserved_work_then_retires_idle_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.resource_budget import reserved_asr_scope

    pool = ASRProcessPool(sdk_process)
    try:
        monkeypatch.setattr(settings, "worker_memory_budget_mb", 1)
        with pytest.raises(ValueError, match="ASR 资源预算不足.*worker_memory_budget_mb=1"):
            pool.execute(request(), timeout_s=0.1, check_cancelled=no_cancel)
        assert not pool.infos()
        with reserved_asr_scope():
            result = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)
        pool.cleanup_idle()
        assert not psutil.pid_exists(result["pid"])
    finally:
        pool.shutdown(0)


def test_worker_priority_tracks_recording_and_recovers_afterwards(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.resource_governor import recording_activity_scope

    monkeypatch.setattr(settings, "performance_profile", "turbo")
    monkeypatch.setattr(settings, "performance_auto_eco_on_recording", True)
    monkeypatch.setattr(settings, "performance_process_priority", "auto")
    parent_priority = psutil.Process().nice()
    pool = ASRProcessPool(sdk_process)
    try:

        def run() -> int:
            return pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)["pid"]

        original = run()
        baseline = psutil.Process(original).nice()
        with recording_activity_scope():
            assert run() == original
            expected = psutil.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else max(10, baseline)
            if sys.platform == "win32" and baseline == psutil.IDLE_PRIORITY_CLASS:
                expected = psutil.IDLE_PRIORITY_CLASS
            assert psutil.Process(original).nice() == expected
            if sys.platform == "linux":
                for thread in psutil.Process(original).threads():
                    assert os.getpriority(os.PRIO_PROCESS, thread.id) == expected
            assert psutil.Process().nice() == parent_priority
        restored = run()
        assert psutil.Process(restored).nice() == baseline
        if restored != original:
            assert sys.platform != "win32" and not psutil.pid_exists(original)
        assert run() == restored
        monkeypatch.setattr(settings, "performance_process_priority", "idle")
        assert run() == restored
        assert psutil.Process(restored).nice() == (psutil.IDLE_PRIORITY_CLASS if sys.platform == "win32" else 19)
    finally:
        pool.shutdown(0)


def test_worker_restores_priority_in_effect_before_first_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "performance_process_priority", "normal")
    pool = ASRProcessPool(sdk_process)
    try:

        def run() -> int:
            return pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)["pid"]

        pid = run()
        child = psutil.Process(pid)
        if sys.platform == "win32":
            # 模拟宿主将新进程置于较低调度档位，不调整测试进程本身。
            child.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        baseline = child.nice()
        monkeypatch.setattr(settings, "performance_process_priority", "idle")
        assert run() == pid
        assert child.nice() == (psutil.IDLE_PRIORITY_CLASS if sys.platform == "win32" else 19)
        monkeypatch.setattr(settings, "performance_process_priority", "normal")
        restored = run()
        assert psutil.Process(restored).nice() == baseline
        if sys.platform == "win32":
            assert restored == pid
            # 再次降级应重新采集宿主的优先级，不得将 idle 提升到 below_normal。
            child.nice(psutil.IDLE_PRIORITY_CLASS)
            for priority in ("below_normal", "normal"):
                monkeypatch.setattr(settings, "performance_process_priority", priority)
                assert run() == pid
                assert child.nice() == psutil.IDLE_PRIORITY_CLASS
    finally:
        pool.shutdown(0)


def test_priority_restore_denied_replaces_only_idle_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "performance_process_priority", "idle")
    pool = ASRProcessPool(sdk_process)
    try:
        first = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)["pid"]
        nice = psutil.Process.nice

        def deny_restore(process: psutil.Process, value: int | None = None) -> int | None:
            if process.pid == first and value is not None:
                raise psutil.AccessDenied(first)
            return nice(process, value)

        monkeypatch.setattr(psutil.Process, "nice", deny_restore)
        monkeypatch.setattr(settings, "performance_process_priority", "normal")
        second = pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)["pid"]
        assert first != second and not psutil.pid_exists(first)
        assert pool.execute(request(), timeout_s=15, check_cancelled=no_cancel)["pid"] == second
    finally:
        pool.shutdown(0)


def test_real_child_returns_silence_with_cpu_vad_without_model_download(
    pcm_wav: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.transcription.isolated import IsolatedPipeline
    from app.core.resource_governor import recording_activity_scope

    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "performance_profile", "turbo")
    monkeypatch.setattr(settings, "performance_auto_eco_on_recording", True)
    # 固定 OS 优先级以验证无须提权时，录制前后始终复用同一模型进程。
    monkeypatch.setattr(settings, "performance_process_priority", "below_normal")
    pool = ASRProcessPool()
    try:
        result = IsolatedPipeline(pool=pool, context={"task_id": 159, "session_id": 1}).transcribe(str(pcm_wav))
        assert result.result_type == "no_speech" and result.primary_status == "not_run"
        assert result.metadata["primary_invoked"] is False and not result.fallback_backend
        assert result.metadata["audio_evidence"]["duration_s"] == 8.336
        assert result.metadata["audio_evidence"]["sample_count"] == 133376
        assert result.metadata["audio_transport"] == "pcm16"
        process = pool._slots[0].process
        assert result.metadata["worker_budget"]["profile"] == "turbo"
        assert result.metadata["worker_budget"]["torch_threads"] is None
        pipeline = IsolatedPipeline(pool=pool, context={"task_id": 160})
        window = pipeline.transcribe_window(str(pcm_wav), 1, 3)
        assert window.result_type == "no_speech" and window.metadata["audio_transport"] == "pcm16"
        assert window.metadata["audio_evidence"]["sample_count"] == 32000
        with recording_activity_scope():
            eco = pipeline.transcribe(str(pcm_wav)).metadata["worker_budget"]
            assert eco["recording_active"] and eco["profile"] == "eco" and eco["batch_size"] == 1
        monkeypatch.setattr(settings, "performance_asr_batch_size", 3)
        after = pipeline.transcribe(str(pcm_wav)).metadata["worker_budget"]
        assert not after["recording_active"] and after["profile"] == "turbo" and after["batch_size"] == 3
        assert pool._slots[0].process is process
    finally:
        pool.shutdown(0)
    assert process.exitcode == 0


def test_resident_torch_threads_follow_next_request_budget(pcm_wav: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.analysis.transcription.isolated import IsolatedPipeline

    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "performance_profile", "turbo")
    pool = ASRProcessPool(cpu_torch_child)
    try:
        pipeline = IsolatedPipeline(pool=pool, context={"task_id": 161})
        workers = set()
        for limit in (1, 3, 1):
            monkeypatch.setattr(settings, "performance_max_cpu_threads", limit)
            budget = pipeline.transcribe(str(pcm_wav)).metadata["worker_budget"]
            assert budget["torch_threads"] == budget["cpu_threads"] == min(limit, os.cpu_count() or 1)
            workers.add(pool._slots[0].process)
        assert len(workers) == 1
    finally:
        pool.shutdown(0)


def test_real_child_preserves_permanent_device_failure_across_requests(
    pcm_wav: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.transcription.isolated import IsolatedPipeline

    pids = tmp_path / "started-processes"
    monkeypatch.setenv("BLC_TEST_CHILD_PIDS", str(pids))
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_primary_device", "cuda")
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    pool = ASRProcessPool(cpu_torch_child)
    try:
        for task_id in (159, 160):
            with pytest.raises(RemoteASRError, match="CPU 版") as caught:
                IsolatedPipeline(pool=pool, context={"task_id": task_id}).transcribe(str(pcm_wav))
            assert not caught.value.retryable
            assert len(pool._device_failures) == 1
            assert len(next(iter(pool._device_failures.values()))) == 1
        assert not pool._slots
        original_scope = next(iter(pool._device_failures))
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
        with pytest.raises(RemoteASRError, match="CPU 版") as caught:
            IsolatedPipeline(pool=pool, context={"task_id": 161}).transcribe(str(pcm_wav))
        assert not caught.value.retryable
        assert not pool._slots
        started = pids.read_text(encoding="ascii").splitlines()
        assert len(started) == len(set(started)) == 3
        assert original_scope in pool._device_failures
        assert len(pool._device_failures) == 2
    finally:
        pool.shutdown(0)
