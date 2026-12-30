# ruff: noqa: D100
from __future__ import annotations

import hashlib
import math
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from app.core.config import settings
from app.core.file_locks import exclusive_file_lock
from app.core.http_limits import MAX_VIDEO_BYTES
from app.core.paths import storage_root
from app.db.import_records import FileReceipt, ImportRecord, get_import, save_import
from app.db.session import get_session

CHUNK_BYTES = 8 * 1024**2


def require_import_space(directory: Path, size: int, *, margin: int = 64 * 1024**2) -> None:
    """在目标盘保留当前录制停机阈值及额外写入余量。"""
    reserve = math.ceil(settings.critical_disk_threshold_gb * 1024**3)
    if shutil.disk_usage(directory).free < size + reserve + margin:
        raise OSError("磁盘空间不足，导入需要为录制保留安全空间")


def write_upload_piece(stream: BinaryIO, directory: Path, data: bytes) -> None:
    """仅在检查空间和写入当前数据块时互斥，不占用客户端传输时间。"""
    with exclusive_file_lock(storage_root() / ".import-write.lock"):
        require_import_space(directory, len(data))
        stream.write(data)
        stream.flush()


def acknowledge(import_id: str, key: str, receipt: FileReceipt) -> ImportRecord:
    """在导入互斥锁内登记已确认的文件或分片。"""
    with get_session() as db:
        record = get_import(import_id, db)
        record.acknowledge(key, receipt)
        save_import(db, record)
    return record


def _stamp(info: os.stat_result) -> str:
    return hashlib.sha256(f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}".encode()).hexdigest()


def verify_video(record: ImportRecord, index: int, path: Path, check: Callable[[], None]) -> None:
    """预处理时在后台分块回读，避免末次 HTTP 请求被大文件校验阻塞。"""
    receipt = record.receipts.get(f"video_{index}" if index else "video")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (receipt and info.st_size != receipt.total):
        raise ValueError("导入视频暂存文件已变化")
    if record.hardlink:
        if not receipt or receipt.link_stamp != _stamp(info):
            raise ValueError("硬链接视频已变化，请重新关联")
    elif receipt and receipt.chain:
        chain = b""
        with path.open("rb") as stream:
            while piece := stream.read(CHUNK_BYTES):
                check()
                digest = hashlib.sha256(chain)
                digest.update(piece)
                chain = digest.digest()
        if chain.hex() != receipt.chain:
            raise ValueError("上传文件与分片摘要不一致，请清理后重新导入")


def _link_source(record: ImportRecord, key: str, target: Path, size: int, modified: int) -> tuple[Path, os.stat_result]:
    name = record.files()[key]
    if Path(name).name != name or "/" in name or "\\" in name or ":" in name or not 0 < size <= MAX_VIDEO_BYTES:
        raise ValueError("本机视频声明无效")
    storage = Path(settings.storage_root).expanduser().resolve()
    raw = record.locations.base(record.locations.raw, storage)
    device = target.parent.stat().st_dev
    match: tuple[Path, os.stat_result] | None = None
    for root in dict.fromkeys((raw, storage)):
        source = root / "import-inbox" / name
        try:
            info = source.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_dev != device
            or info.st_size != size
            or info.st_mtime_ns // 1_000_000 != modified
            or source.resolve(strict=True) != source
        ):
            continue
        if match and not os.path.samestat(match[1], info):
            raise ValueError("两个收件目录中存在匹配的不同视频，请重命名后再选择")
        match = source, info
    if match is None:
        raise ValueError("同盘收件目录中没有匹配的普通视频")
    return match


def _discard_new_link(target: Path, original: os.stat_result) -> None:
    try:
        current = target.lstat()
    except FileNotFoundError:
        return
    # 外部程序可能已替换目标或移走原件，不删除未知文件或仅存的一份。
    if current.st_nlink > 1 and os.path.samestat(original, current) and target.resolve(strict=True) == target:
        target.unlink(missing_ok=True)


def link_video(record: ImportRecord, key: str, target: Path, size: int, modified: int) -> ImportRecord:
    """仅登记本机管理员所选的同盘普通视频，重试可复用同一原件的已有链接。"""
    source, info = _link_source(record, key, target, size, modified)
    stamp = _stamp(info)
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        created = False
    else:
        created = True
    confirmed = False
    try:
        linked = target.lstat()
        if (
            not stat.S_ISREG(linked.st_mode)
            or not os.path.samestat(info, linked)
            or _stamp(linked) != stamp
            or source.resolve(strict=True) != source
            or _stamp(source.lstat()) != stamp
        ):
            raise ValueError("本机文件身份已变化，无法关联")
        updated = acknowledge(
            record.id, key, FileReceipt(received=size, total=size, modified=modified, link_stamp=stamp)
        )
        confirmed = True
        return updated
    finally:
        if created and not confirmed:
            _discard_new_link(target, info)


def append_chunk(
    record: ImportRecord, key: str, target: Path, offset: int, total: int, modified: int, data: bytearray
) -> ImportRecord:
    """进度以数据库确认的完整分片为准，断电后仅覆盖未确认的尾部。"""
    previous = record.receipts.get(key)
    if offset != (previous.received if previous else 0) or (
        previous and (previous.total != total or previous.modified != modified)
    ):
        raise ValueError("分片位置或文件身份不一致，请重新核对导入进度")
    if len(data) != min(CHUNK_BYTES, total - offset) or not data:
        raise ValueError("分片长度不完整")
    partial = target.with_suffix(target.suffix + ".part")
    with exclusive_file_lock(storage_root() / ".import-write.lock"):
        require_import_space(target.parent, len(data))
        _write_chunk(target, partial, offset, data)
    digest = hashlib.sha256(bytes.fromhex(previous.chain) if previous else b"")
    digest.update(data)
    received = offset + len(data)
    if received == total:
        partial.replace(target)
    return acknowledge(
        record.id, key, FileReceipt(received=received, total=total, chain=digest.hexdigest(), modified=modified)
    )


def _write_chunk(target: Path, partial: Path, offset: int, data: bytearray) -> None:
    # 末片已改名但事务未提交时，按上次确认位置重新写入末片。
    if target.exists() and not partial.exists():
        target.replace(partial)
    if partial.is_symlink():
        raise ValueError("上传暂存路径不可信")
    if partial.exists():
        info = partial.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < offset:
            raise ValueError("上传暂存副本缺失或身份不符")
    elif offset:
        raise ValueError("上传暂存副本已失效，请重新上传")
    with partial.open("r+b" if partial.exists() else "xb") as stream:
        stream.seek(offset)
        stream.truncate()
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
