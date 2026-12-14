"""应用层统一跨进程排他文件锁入口，复用便携启动器共享的无第三方依赖实现。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from config.file_locks import FileLock

__all__ = ["FileLock", "acquire_file_lock", "exclusive_file_lock"]


@contextmanager
def exclusive_file_lock(path: str | Path, *, timeout: float = 120.0) -> Iterator[None]:
    """在固定锁文件路径上获取跨进程排他锁，退出时仅释放 OS 句柄而不删除锁文件。"""
    with FileLock(Path(path)).acquire(timeout=timeout):
        yield


def acquire_file_lock(path: str | Path, *, timeout: float = 0.0) -> Callable[[], None]:
    """非上下文方式获取跨进程排他锁并返回幂等释放函数。"""
    return FileLock(Path(path)).acquire_handle(timeout=timeout)
