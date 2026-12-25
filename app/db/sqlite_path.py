# ruff: noqa: D100
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

from sqlalchemy.engine import URL


def is_file_uri(url: URL) -> bool:
    """仅在驱动启用 URI 选项时解释 file: 文件名。"""
    return bool(
        url.database
        and url.database.startswith("file:")
        and str(url.query.get("uri", "")).strip().lower() in {"true", "yes", "on", "1", "y", "t"}
    )


def sqlite_file(url: URL) -> Path | None:
    """解析 SQLite 文件身份。进程内存库没有可备份的文件。"""
    if url.get_backend_name() != "sqlite":
        raise ValueError("数据库操作仅支持 SQLite")
    name = url.database
    if not name or name == ":memory:":
        return None
    if is_file_uri(url):
        parsed = urlsplit(name)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raise ValueError("SQLite 文件 URI 必须使用本机路径")
        name = unquote(parsed.path, errors="strict")
        if url.query.get("mode") == "memory" or name == ":memory:":
            return None
        if not name or "\x00" in name:
            raise ValueError("SQLite 文件 URI 路径无效")
        if os.name == "nt" and name.startswith("/") and name[2:4] == ":/":
            name = name[1:]
    return Path(name)
