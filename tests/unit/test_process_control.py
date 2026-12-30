"""可取消子进程执行工具测试。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
import pytest

from app.core.process_control import ProcessCancelledError, ProcessShutdownError, run_cancellable


def test_expired_shutdown_allows_pipe_reader_to_report_eof_but_still_bounds_wait() -> None:
    from concurrent.futures import Future
    from threading import Timer

    from app.core.process_control import _WindowsPipes
    from app.core.supervisor import shutdown_scope

    pipes = _WindowsPipes()
    read_fd, write_fd = os.pipe()
    with ThreadPoolExecutor(max_workers=1) as pool, shutdown_scope(0):
        result: Future[str | bytes] = Future()
        pipes.readers["stdout"] = result
        pool.submit(pipes._read, os.fdopen(read_fd, "rb"), result)
        os.write(write_fd, b"final")
        closer = Timer(0.02, os.close, args=(write_fd,))
        closer.start()
        try:
            assert pipes.output() == (b"final", None)
        finally:
            closer.join()
        pipes.readers["stderr"] = Future()
        with pytest.raises(TimeoutError, match="等待输出管道关闭超时"):
            pipes.wait_closed()


def test_run_cancellable_returns_completed_process() -> None:
    """正常命令返回标准 CompletedProcess。"""
    result = run_cancellable(
        [sys.executable, "-c", "print('ok')"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "ok"


def test_run_cancellable_terminates_process_on_cancel() -> None:
    """取消检查为真后迅速终止子进程。"""
    started = time.monotonic()

    with pytest.raises(ProcessCancelledError):
        run_cancellable(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cancel_check=lambda: time.monotonic() - started > 0.2,
            timeout=10,
            poll_interval_s=0.05,
        )

    assert time.monotonic() - started < 5


def test_run_cancellable_enforces_timeout() -> None:
    """超时会终止进程并抛出 TimeoutExpired。"""
    with pytest.raises(subprocess.TimeoutExpired):
        run_cancellable(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=0.2,
            poll_interval_s=0.05,
        )


def test_timeout_caps_long_poll_and_preserves_both_pipes() -> None:
    command = [
        sys.executable,
        "-u",
        "-c",
        "import sys,time; sys.stdout.write('out'); sys.stderr.write('err'); time.sleep(4)",
    ]
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run_cancellable(command, capture_output=True, timeout=2, poll_interval_s=10)
    assert caught.value.timeout == 2
    assert caught.value.stdout == b"out"
    assert caught.value.stderr == b"err"


def test_command_drains_large_pipes_and_closes_unused_stdin() -> None:
    command = [
        sys.executable,
        "-c",
        "import sys; assert not sys.stdin.read(); "
        "sys.stderr.buffer.write(b'e' * 1048576); sys.stdout.buffer.write(b'o' * 1048576); sys.exit(7)",
    ]
    with pytest.raises(subprocess.CalledProcessError) as caught:
        run_cancellable(command, stdin=subprocess.PIPE, capture_output=True, check=True, timeout=10)
    assert caught.value.returncode == 7
    assert caught.value.stdout == b"o" * 1048576
    assert caught.value.stderr == b"e" * 1048576


def test_parent_exit_stops_inherited_writer_before_late_output() -> None:
    # Windows 等待直接进程的句柄，即使轮询间隔很长，也应在父进程退出时立即回收后代。
    command = [
        sys.executable,
        "-c",
        "import subprocess,sys; "
        "subprocess.Popen([sys.executable, '-c', \"import time; time.sleep(5); print('late')\"]); "
        "print('parent')",
    ]
    result = run_cancellable(
        command, capture_output=True, text=True, timeout=15, poll_interval_s=10 if os.name == "nt" else 0.05
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "parent"


def test_invalid_text_reaches_caller_as_decode_error() -> None:
    command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes([255]))"]
    with pytest.raises(UnicodeDecodeError):
        run_cancellable(command, stdout=subprocess.PIPE, text=True, encoding="utf-8", timeout=10)


def test_shutdown_refuses_new_command_before_launch(tmp_path: Path) -> None:
    from app.pipeline.lifecycle import shutdown_event

    marker = tmp_path / "unexpected.txt"
    shutdown_event.set()
    try:
        with pytest.raises(ProcessShutdownError):
            run_cancellable([sys.executable, "-c", f"from pathlib import Path;Path({str(marker)!r}).touch()"])
        assert not marker.exists()
    finally:
        shutdown_event.clear()


def _descendant_command(pid_file: Path, *, parent_exit: bool = False) -> list[str]:
    # 文件出现即触发取消或回收，只在 PID 完整写入并关闭后发布信号。
    script = (
        "import subprocess,sys,time; from pathlib import Path; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(300)']); "
        "print('owned', flush=True); print('started', file=sys.stderr, flush=True); "
        f"target=Path({str(pid_file)!r}); tmp=target.with_suffix('.tmp'); "
        "tmp.write_text(str(child.pid)); tmp.replace(target); " + ("sys.exit(0)" if parent_exit else "time.sleep(300)")
    )
    return [sys.executable, "-c", script]


def _assert_descendant_stopped(pid_file: Path) -> None:
    assert pid_file.is_file()
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while psutil.pid_exists(pid):
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return
        except psutil.NoSuchProcess:
            return
        assert time.monotonic() < deadline, f"owned descendant is still alive: {pid}"
        time.sleep(0.02)


@pytest.mark.parametrize("reason", ["cancel", "timeout", "parent_exit"])
def test_owned_command_reaps_descendant_and_preserves_unrelated_process(tmp_path: Path, reason: str) -> None:
    pid_file = tmp_path / "child.pid"
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        command = _descendant_command(pid_file, parent_exit=reason == "parent_exit")
        if reason == "parent_exit":
            result = run_cancellable(command, capture_output=True, timeout=10, poll_interval_s=0.05)
            assert result.returncode == 0
            assert result.stdout.strip() == b"owned"
            assert result.stderr.strip() == b"started"
        else:
            error = ProcessCancelledError if reason == "cancel" else subprocess.TimeoutExpired
            with pytest.raises(error) as caught:
                run_cancellable(
                    command,
                    cancel_check=pid_file.exists if reason == "cancel" else None,
                    capture_output=True,
                    timeout=2 if reason == "timeout" else 10,
                    poll_interval_s=0.05,
                )
            if reason == "timeout":
                assert isinstance(caught.value, subprocess.TimeoutExpired)
                assert caught.value.stdout.strip() == b"owned"
                assert caught.value.stderr.strip() == b"started"
        _assert_descendant_stopped(pid_file)
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)


def test_worker_cleanup_reaps_registered_command_without_competing_for_output(tmp_path: Path) -> None:
    from app.pipeline.lifecycle import cleanup_subprocesses

    pid_file = tmp_path / "child.pid"
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(
            run_cancellable, _descendant_command(pid_file), capture_output=True, timeout=15, poll_interval_s=0.05
        )
        try:
            deadline = time.monotonic() + 10
            while not pid_file.exists():
                assert not pending.done()
                assert time.monotonic() < deadline
                time.sleep(0.02)
            cleanup_subprocesses()
            result = pending.result(timeout=5)
            assert result.returncode != 0
            _assert_descendant_stopped(pid_file)
        finally:
            cleanup_subprocesses()


def test_cleanup_failure_keeps_ownership_and_cleans_other_commands() -> None:
    from app.analysis.transcription.process_tree import ProcessTree
    from app.pipeline import lifecycle

    class FailingTree(ProcessTree):
        fails = True

        def terminate(self) -> None:
            if self.fails:
                raise OSError("tree termination unavailable")
            super().terminate()

    first = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    second = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    failed = FailingTree(first.pid)
    lifecycle.track_subprocess(first, failed)
    lifecycle.track_subprocess(second, ProcessTree(second.pid))
    try:
        with pytest.raises(ExceptionGroup, match="进程树清理失败"):
            lifecycle.cleanup_subprocesses()
        assert first in lifecycle._subprocesses
        assert second not in lifecycle._subprocesses
        assert second.poll() is not None
    finally:
        failed.fails = False
        lifecycle.cleanup_subprocesses()
        first.wait(timeout=5)
        second.wait(timeout=5)


@pytest.mark.parametrize("normalization", [False, True])
def test_short_command_cannot_execute_before_windows_job_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, normalization: bool
) -> None:
    from app.analysis.transcription import audio_normalization
    from app.core import process_control

    marker = tmp_path / "started.txt"
    command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('started')"]
    owned_tree = process_control.ProcessTree

    def delayed_attachment(pid: int) -> process_control.ProcessTree:
        # 确定性放大原先短命 FFmpeg 先退出、后 AssignProcessToJobObject 的窗口。
        time.sleep(0.25)
        if os.name == "nt":
            assert not marker.exists(), "child executed before job ownership"
        return owned_tree(pid)

    monkeypatch.setattr(process_control, "ProcessTree", delayed_attachment)
    if normalization:
        result = audio_normalization._run_normalization(command, lambda: None)
    else:
        result = process_control.run_cancellable(command, capture_output=True, timeout=10)
    assert result.returncode == 0
    assert marker.read_text() == "started"


def test_resume_error_keeps_process_registered_until_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import process_control
    from app.pipeline import lifecycle

    started: list[subprocess.Popen[str] | subprocess.Popen[bytes]] = []

    def denied(tree: process_control.ProcessTree) -> None:
        owned = [process for process, owner in lifecycle._subprocesses.items() if owner is tree]
        assert len(owned) == 1
        started.extend(owned)
        raise PermissionError("resume denied")

    monkeypatch.setattr(process_control.ProcessTree, "resume_suspended", denied)
    with pytest.raises(PermissionError, match="resume denied"):
        run_cancellable([sys.executable, "-c", "import time; time.sleep(60)"], capture_output=True, timeout=5)
    assert started[0].poll() is not None
    assert started[0] not in lifecycle._subprocesses
