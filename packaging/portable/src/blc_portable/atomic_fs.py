"""Portable-safe atomic filesystem operations."""

from __future__ import annotations

import logging
import os
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path

WINDOWS_TRANSIENT_REPLACE_ERRORS = frozenset({5, 32, 33})
DEFAULT_REPLACE_ATTEMPTS = 7
DEFAULT_REPLACE_DELAY_SECONDS = 0.05
MAX_REPLACE_DELAY_SECONDS = 0.5


def replace_with_retry(
    source: str | Path,
    target: str | Path,
    *,
    attempts: int = DEFAULT_REPLACE_ATTEMPTS,
    initial_delay: float = DEFAULT_REPLACE_DELAY_SECONDS,
) -> None:
    """Atomically replace a path, retrying only transient Windows lock errors.

    Antivirus and indexing processes can briefly hold a newly written file or
    directory on Windows. Other platforms and non-transient errors are raised
    immediately so permanent permission and path failures remain visible.

    :param source: Source file or directory.
    :param target: Destination file or directory.
    :param attempts: Total replace attempts, including the first call.
    :param initial_delay: Initial retry delay in seconds.
    :raises ValueError: If retry arguments are invalid.
    :raises OSError: If replacement fails permanently or retries are exhausted.
    """
    _retry_locks(lambda: os.replace(source, target), attempts, initial_delay)


def rmtree_with_retry(path: Path) -> None:
    """清理已结束的安装临时目录，失败时保留原安装结果。"""
    try:
        _retry_locks(lambda: shutil.rmtree(path), DEFAULT_REPLACE_ATTEMPTS, DEFAULT_REPLACE_DELAY_SECONDS)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and not path.exists():
            return
        logging.getLogger(__name__).warning("安装临时目录清理失败 %s：%s", path, exc)


def _retry_locks(operation: Callable[[], None], attempts: int, initial_delay: float) -> None:
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    if initial_delay < 0:
        raise ValueError("initial_delay must not be negative")

    for attempt in range(attempts):
        try:
            operation()
            return
        except OSError as exc:
            transient = sys.platform == "win32" and getattr(exc, "winerror", None) in WINDOWS_TRANSIENT_REPLACE_ERRORS
            if not transient or attempt == attempts - 1:
                raise
            delay = min(initial_delay * (2**attempt), MAX_REPLACE_DELAY_SECONDS)
            time.sleep(delay)
