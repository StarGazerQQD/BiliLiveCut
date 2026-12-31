"""支持超时和协作取消的子进程执行工具。"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, wait
from threading import Thread
from typing import IO, Any

from app.analysis.transcription.process_tree import ProcessTree
from app.core.execution import retain_cleanup
from app.core.process_spawn import SpawnPlan, pipe_drain_timeout
from app.core.sanitize import safe_exception_summary
from app.core.supervisor import remaining_shutdown


class ProcessCancelledError(RuntimeError):
    """外部命令因用户取消而终止。"""


class ProcessShutdownError(ProcessCancelledError):
    """服务关闭中止了受监管命令，可安全重新排队且不计为业务失败。"""


class _WindowsPipes:
    """每条管道只读一次，监管线程独立等待进程句柄，不依赖后代关闭写端。"""

    def __init__(self) -> None:
        self.readers: dict[str, Future[str | bytes]] = {}

    def start(self, process: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
        """关闭不用的输入，分别排空两条输出管道。"""
        streams = {"stdout": process.stdout, "stderr": process.stderr}
        try:
            if process.stdin is not None:
                process.stdin.close()
            for name, stream in streams.items():
                if stream is not None:
                    result: Future[str | bytes] = Future()
                    reader = Thread(
                        target=self._read, args=(stream, result), name=f"blc-{name}-{process.pid}", daemon=True
                    )
                    reader.start()
                    self.readers[name] = result
        finally:
            for name, stream in streams.items():
                if stream is not None and name not in self.readers:
                    stream.close()

    @staticmethod
    def _read(stream: IO[str] | IO[bytes], result: Future[str | bytes]) -> None:
        try:
            with stream:
                data = stream.read()
        except BaseException as error:
            result.set_exception(error)
        else:
            result.set_result(data)

    def wait_closed(self) -> None:
        """进程树回收后，两条管道共用等待时间，至少给读取线程 200 毫秒交付 EOF。"""
        if wait(self.readers.values(), timeout=pipe_drain_timeout(3)).not_done:
            raise TimeoutError("所属命令进程树已终止，等待输出管道关闭超时")

    def output(self) -> tuple[str | bytes | None, str | bytes | None]:
        """转交已关闭管道的输出或原始读取异常。"""
        self.wait_closed()
        stdout = self.readers.get("stdout")
        stderr = self.readers.get("stderr")
        return stdout.result() if stdout else None, stderr.result() if stderr else None


def run_cancellable(
    command: Sequence[str],
    *,
    cancel_check: Callable[[], bool] | None = None,
    timeout: float | None = None,
    check: bool = False,
    capture_output: bool = False,
    text: bool = False,
    poll_interval_s: float = 0.2,
    governed: bool = True,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """监管外部命令及后代；kwargs 仅透传 Popen 选项，取消/超时确认进程树退出。"""
    if capture_output:
        if "stdout" in kwargs or "stderr" in kwargs:
            raise ValueError("capture_output 不能与 stdout/stderr 同时使用")
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    from app.pipeline.lifecycle import shutdown_event, track_subprocess, untrack_subprocess

    if shutdown_event.is_set():
        raise ProcessShutdownError("服务正在关闭，不再启动媒体命令")
    with SpawnPlan(command, {**kwargs, "text": text}) as plan:
        process = subprocess.Popen(plan.command, **plan.options)

        def cleanup_starting() -> None:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=3)

        release_starting = retain_cleanup(cleanup_starting)
        try:
            tree = ProcessTree(process.pid)
        except BaseException:
            cleanup_starting()
            release_starting()
            raise
        plan.attach(tree)
        track_subprocess(process, tree)
        pipes: _WindowsPipes | None = None

        def cleanup() -> None:
            terminate_owned_process(process, tree, drain_output=pipes is None)
            if pipes is not None:
                pipes.wait_closed()
            untrack_subprocess(process)

        release = retain_cleanup(cleanup)
        release_starting()
        try:
            if governed:
                from app.core.resource_governor import apply_subprocess_priority

                apply_subprocess_priority(process.pid)
            tree.resume_suspended()
            plan.confirm()
        except BaseException:
            cleanup()
            release()
            raise
    started = time.monotonic()
    expired: subprocess.TimeoutExpired | None = None
    stdout = stderr = None
    try:
        while True:
            if shutdown_event.is_set():
                raise ProcessShutdownError("服务关闭，中止媒体命令")
            if cancel_check is not None and cancel_check():
                raise ProcessCancelledError("用户取消了外部处理")
            if os.name == "nt" and pipes is None:
                pipes = _WindowsPipes()
                pipes.start(process)
            interval = poll_interval_s
            if timeout is not None:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    expired = subprocess.TimeoutExpired(command, timeout)
                    raise expired
                interval = min(interval, remaining)
            try:
                if pipes is not None:
                    process.wait(timeout=interval)
                else:
                    stdout, stderr = process.communicate(timeout=interval)
            except subprocess.TimeoutExpired:
                if process.poll() is None:
                    continue
                # 命令已退出但后代仍继承管道，先收尾进程树再排空输出。
                tree.terminate()
                if pipes is None:
                    stdout, stderr = process.communicate(timeout=pipe_drain_timeout(3))
            if shutdown_event.is_set():
                raise ProcessShutdownError("服务关闭，中止媒体命令")
            break
    except BaseException as error:
        # 取消回调或管道读取本身异常也必须回收子进程。
        try:
            stdout, stderr = terminate_owned_process(process, tree, drain_output=pipes is None)
            if pipes is not None:
                stdout, stderr = pipes.output()
            if expired is not None:
                expired.output, expired.stderr = stdout, stderr
        except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as cleanup_error:
            error.add_note(f"子进程清理失败: {safe_exception_summary(cleanup_error)}")
        raise
    else:
        if pipes is not None:
            tree.terminate()
            stdout, stderr = pipes.output()
    finally:
        tree.terminate()
        if process.poll() is not None and (pipes is None or all(reader.done() for reader in pipes.readers.values())):
            untrack_subprocess(process)
            release()
    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    if check and result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command, output=stdout, stderr=stderr)
    return result


def terminate_owned_process(
    process: subprocess.Popen[str] | subprocess.Popen[bytes], tree: ProcessTree, *, drain_output: bool = True
) -> tuple[str | bytes | None, str | bytes | None]:
    """先等待直接子进程停止，再终止独占后代并排空管道、确认父进程退出。"""
    if process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass  # 子进程在 poll 与 terminate 之间退出。
    try:
        process.wait(timeout=remaining_shutdown(3))
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    tree.terminate()
    if drain_output:
        return process.communicate(timeout=pipe_drain_timeout(3))
    process.wait(timeout=pipe_drain_timeout(3))
    return None, None
