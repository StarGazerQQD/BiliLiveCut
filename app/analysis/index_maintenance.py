# ruff: noqa: D100
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from loguru import logger
from pydantic import ValidationError

from app.analysis.vector_store import DamagedIndex, Manifest, checked, current

if TYPE_CHECKING:
    from pathlib import Path


def reusable(root: Path, library: str, *, pending: bool = False) -> Manifest | None:
    """仅后台可从损坏的清单或文件重建，读者始终拒绝旧数据。"""
    try:
        return current(root, library, pending=pending)
    except (FileNotFoundError, DamagedIndex, ValidationError) as exc:
        logger.warning("混合索引需要重建，类型 {}", type(exc).__name__)
        return None


def mark(root: Path, generation: str, library: str) -> None:
    """写入归属标记，回收时只处理已知媒体库创建的派生文件。"""
    with checked(root, generation + ".owner").open("xb") as f:
        f.write(library.encode("ascii"))


def collect(root: Path, library: str, keep: set[str]) -> None:
    """仅在持有构建锁时调用。旧映射被占用时推迟到下次检查。"""
    for marker in root.glob("*.owner"):
        name = marker.stem
        if not re.fullmatch("[a-f0-9]{32}", name) or name in keep:
            continue
        try:
            owner = checked(root, marker.name)
            if owner.stat().st_size != 32 or owner.read_bytes() != library.encode("ascii"):
                continue
            for suffix in (".db-journal", ".db", ".f32", ".tmp", ".owner"):
                checked(root, name + suffix).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            logger.debug("延后清理已停用的派生索引，类型 {}", type(exc).__name__)
