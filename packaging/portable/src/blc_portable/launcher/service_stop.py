from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from types import FrameType


class ServiceStop:
    """让启动器主线程统一负责关闭管道、等待服务和回收进程树。"""

    def __init__(self) -> None:
        self.requested = False
        self.force = False
        self.finished = threading.Event()
        self.close_deadline: float | None = None

    def on_break(self, _number: int, _frame: FrameType | None) -> None:
        """首次通知服务收尾，再次触发时结束等待。"""
        if self.requested:
            self.force = True
        self.requested = True

    def on_console(self, event: int) -> bool:
        """只处理关闭类事件，让系统线程有界等待主线程回收进程树。"""
        if event not in {2, 5, 6}:  # CTRL_CLOSE_EVENT、CTRL_LOGOFF_EVENT、CTRL_SHUTDOWN_EVENT
            return False
        # 默认关闭限时约为 5 秒。回调不做控制台 I/O，预留最终回收时间。
        if self.close_deadline is None:
            self.close_deadline = time.monotonic() + 3.5
        self.requested = True
        self.finished.wait(timeout=4)
        return True

    def wait_for_exit(self, child: subprocess.Popen[bytes], timeout: float) -> None:
        """等待子进程退出，并随时采用更短的控制台关闭期限。"""
        deadline = time.monotonic() + timeout
        while not self.force and child.poll() is None:
            remaining = min(deadline, self.close_deadline or deadline) - time.monotonic()
            if remaining <= 0:
                return
            try:
                child.wait(timeout=min(remaining, 0.25))
            except subprocess.TimeoutExpired:
                continue


@contextmanager
def service_signals() -> Iterator[ServiceStop]:
    """在各次重启之间保留停止请求，退出时恢复调用方的信号处理。"""
    stop = ServiceStop()
    if os.name != "nt":
        yield stop
        return
    handler = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(stop.on_console)
    register = ctypes.WinDLL("kernel32", use_last_error=True).SetConsoleCtrlHandler
    register.argtypes = [type(handler), wintypes.BOOL]
    register.restype = wintypes.BOOL
    previous = signal.signal(signal.SIGBREAK, stop.on_break)
    try:
        if not register(handler, True):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield stop
        finally:
            stop.finished.set()
            if not register(handler, False):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        signal.signal(signal.SIGBREAK, previous if previous is not None else signal.SIG_DFL)
