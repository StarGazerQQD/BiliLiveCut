"""操作系统相关的小工具。

目前提供跨平台"在文件管理器中打开目录"的能力,用于上传模块关闭时在直播结束后
弹出切片所在目录。无图形环境或无权限时返回失败，不影响录制。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from threading import Thread

from loguru import logger


def open_path(path: str | Path, *, existing_directory: bool = False) -> bool:
    """在系统文件管理器中打开一个目录或文件所在位置。

    * Windows:``os.startfile``;
    * macOS:``open``;
    * Linux:``xdg-open``。

    :param path: 目录或文件路径。
    :param existing_directory: 仅打开指定的现存目录。
    :returns: 成功发起打开返回 ``True``;失败返回 ``False``(不抛异常)。
    """
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        logger.debug("无图形会话，跳过打开目录: {}", path)
        return False
    p = Path(path)
    if existing_directory and not p.is_dir():
        return False
    target = str(p if existing_directory or p.exists() else p.parent)
    try:
        if sys.platform.startswith("win"):
            os.startfile(target)  # type: ignore[attr-defined]  # noqa: S606 - 仅打开本机目录
        else:
            process = subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", target])
            try:
                Thread(target=process.wait, name="desktop-opener-wait", daemon=True).start()
            except RuntimeError:
                # 解释器关闭时可能拒绝启动新线程，已启动的子进程仍需回收。
                logger.warning("无法启动目录打开进程的回收线程，等待进程退出")
                process.wait()
        logger.info("已请求打开目录: {}", target)
        return True
    except (OSError, ValueError, NotImplementedError, subprocess.SubprocessError) as exc:
        logger.warning("打开目录失败 {}: {}", target, exc)
        return False
