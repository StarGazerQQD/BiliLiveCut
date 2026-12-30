"""Append-only per-session archives, separate from sampled analysis records."""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Literal

from loguru import logger
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import String, cast
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from app.core.config import settings
from app.core.recording_storage import RecordingStorage
from app.core.sanitize import safe_exception_summary
from app.db.entities import AppSetting, RecordingSession
from app.plugins.live_source import SourceRoom
from app.recording.archive_reader import MAX_ARCHIVE_ROW_BYTES
from app.recording.session_storage import (
    LOCATION_PREFIX,
    OWNER_PREFIX,
    check_archive_header,
    check_directory,
    get_locations,
    session_identity,
    verify_storage,
)


def archive_path(session_id: int, locations: RecordingStorage | None = None) -> Path:
    """Resolve the fixed archive path without creating directories or escaping storage."""
    if session_id <= 0:
        raise ValueError("场次编号必须为正整数")
    if locations is None:
        from app.db.session import get_session

        with get_session() as db:
            locations = get_locations(db, session_id)
    expected = locations.session_dir(session_id, Path(settings.storage_root), danmaku=True) / "danmaku.jsonl"
    path = expected.resolve()
    if path != expected:
        raise ValueError("弹幕档案路径不能重定向到其他位置")
    return path


def archive_view(session_id: int) -> dict[str, object]:
    """Report archive availability without creating files or exposing local paths."""
    try:
        path = archive_path(session_id)
        if not path.is_file():
            return {"available": False}
        with path.open("rb") as stream:
            _verify_archive(stream, session_id)
        return {"available": True}
    except (OSError, ValueError):
        return {"available": False}


def archive_views(db: Session, session_ids: tuple[int, ...]) -> dict[int, dict[str, object]]:
    """按页核对档案归属，页面内的场次共用一次数据库查询。"""
    result: dict[int, dict[str, object]] = {sid: {"available": False} for sid in session_ids}
    location = aliased(AppSetting)
    rows = db.exec(
        select(
            RecordingSession.id,
            RecordingSession.error_message,
            RecordingSession.started_at,
            AppSetting.value,
            location.value,
        )
        .outerjoin(AppSetting, AppSetting.key == OWNER_PREFIX + cast(RecordingSession.id, String))
        .outerjoin(location, location.key == LOCATION_PREFIX + cast(RecordingSession.id, String))
        .where(RecordingSession.id.in_(session_ids))
    ).all()
    for sid, error, started, owner, location_json in rows:
        try:
            locations = RecordingStorage.model_validate_json(location_json) if location_json else RecordingStorage()
            path = archive_path(sid, locations)
            if not path.is_file():
                continue
            check_directory(sid, owner, error, locations)
            with path.open("rb") as stream:
                check_archive_header(stream, locations.source_session_id or sid, owner, started)
        except (ValueError, OSError):
            continue
        result[sid] = {"available": True}
    return result


class _Object(BaseModel):
    """校验完整 JSON 对象，广播内容无需转换成嵌套 Python 对象。"""


_MESSAGE = TypeAdapter(dict[str, object])
_REENCODE = re.compile(rb"[\r\n]|NaN|Infinity|[0-9][eE]\+?[0-9]{3}")


def _packet(body: bytes, candidate: bool) -> tuple[bytes | dict[str, object], dict[str, object] | None] | None:
    """仅允许完整单行对象直接归档，特殊输入继续走严格的原有写入路径。"""
    if not _REENCODE.search(body):
        try:
            if candidate:
                return body, _MESSAGE.validate_json(body)
            _Object.model_validate_json(body)
        except ValidationError:
            # 标准解析器兼容孤立代理码点等输入，重新编码时仍须通过归档校验。
            pass
        else:
            return body, None
    try:
        value = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        # 超出解释器整数位数限制时抛出普通 ValueError，只丢弃这一条坏消息。
        return None
    return (value, value if candidate else None) if isinstance(value, dict) else None


class DanmakuArchive:
    """Flush complete JSONL records without changing database sampling semantics."""

    def __init__(
        self,
        session_id: int,
        room: SourceRoom,
        *,
        storage_identity: str | None = None,
        locations: RecordingStorage | None = None,
    ) -> None:
        self.session_id = session_id
        self._storage_identity = storage_identity
        self._locations = locations or RecordingStorage()
        self.room = room
        self.error: str | None = None
        self._lock = threading.Lock()
        self._started = False
        self._reuse = False
        self._stream: BinaryIO | None = None
        self._written = 0

    def begin_stream(self) -> None:
        """在采集循环存活期间复用当前场次的文件。"""
        with self._lock:
            self._reuse = True

    def end_stream(self) -> None:
        """采集停止或取消时释放文件，允许后续场次操作。"""
        with self._lock:
            self._reuse = False
            self._close()

    def _close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.close()
            except OSError as exc:
                self._fail(exc)

    def start(self) -> None:
        """Create an identifiable empty-session archive, preserving existing contents."""
        with self._lock:
            if self._started or self.error:
                return
            self._write("session", [{}])
            self._started = True

    def append(self, payloads: list[dict[str, object]], *, event_format: Literal["raw", "normalized"]) -> None:
        """Persist received messages before sampling; file failure leaves capture running."""
        with self._lock:
            if self.error or not payloads:
                return
            self._write(event_format, payloads)
            self._started = True

    def append_packets(self, packets: list[tuple[bytes, bool]]) -> list[dict[str, object]]:
        """保存采样前的全部有效消息，归档失败时仍返回可入库的候选。"""
        messages: list[dict[str, object]] = []
        payloads: list[bytes | dict[str, object]] = []
        for body, candidate in packets:
            packet = _packet(body, candidate)
            if packet is not None:
                payload, message = packet
                payloads.append(payload)
                if message is not None:
                    messages.append(message)
        with self._lock:
            if not self.error and payloads:
                self._write("raw", payloads)
                self._started = True
        return messages

    def _lines(self, kind: str, payloads: Sequence[bytes | dict[str, object]]) -> bytearray:
        metadata = {
            "version": 1,
            **({"storage_identity": self._storage_identity} if kind == "session" and self._storage_identity else {}),
            "kind": kind,
            "session_id": self.session_id,
            "platform": self.room.platform,
            "source_id": self.room.source_id,
        }
        prefix = json.dumps(metadata, ensure_ascii=False, allow_nan=False).encode("utf-8")[:-1] + b', "received_at": "'
        data = bytearray()
        for payload in payloads:
            start = len(data)
            data.extend(prefix)
            data.extend(datetime.now(UTC).isoformat().encode("ascii"))
            data.extend(b'", "payload": ')
            body = (
                payload
                if isinstance(payload, bytes)
                else json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            )
            available = MAX_ARCHIVE_ROW_BYTES - (len(data) - start) - 1
            if len(body) > available:
                # 原始帧可能带有大量无关空白。先紧凑编码，再按包含场次信息的完整行检查。
                value = json.loads(body.decode("utf-8")) if isinstance(payload, bytes) else payload
                body = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
                if len(body) > available:
                    raise ValueError("弹幕归档单行超过互动索引读取上限")
            data.extend(body)
            data.extend(b"}\n")
        return data

    def _write(self, kind: str, payloads: Sequence[bytes | dict[str, object]]) -> None:
        try:
            if self._locations.source_session_id is not None:
                raise ValueError("历史引用场次的弹幕原档只读")
            path = archive_path(self.session_id, self._locations)
            if session_identity(path.parent) != self._storage_identity:
                raise ValueError("弹幕档案写入目录的场次身份不一致")
            if not self._started and kind != "session":
                data = self._lines("session", [{}])
                data.extend(self._lines(kind, payloads))
            else:
                data = self._lines(kind, payloads)
            if self._stream is None:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._stream = path.open("a+b")
            stream = self._stream
            info = os.fstat(stream.fileno())
            if not os.path.samestat(path.stat(), info) or info.st_nlink != 1:
                raise ValueError("弹幕档案已被替换或存在额外硬链接")
            if info.st_size < self._written:
                raise ValueError("已开始写入的弹幕档案被截断")
            if info.st_size:
                stream.seek(0)
                header = check_archive_header(stream, self.session_id, self._storage_identity)
                if (header.platform, header.source_id) != (self.room.platform, self.room.source_id):
                    raise ValueError("弹幕档案直播源不一致")
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    raise ValueError("弹幕档案尾行不完整")
            if stream.write(data) != len(data):
                raise OSError("弹幕档案未写入完整批次")
            stream.flush()
            self._written = stream.tell()
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            self._fail(exc)
        finally:
            if self.error or not self._reuse:
                self._close()

    def _fail(self, exc: Exception) -> None:
        if not self.error:
            self.error = f"弹幕原始档写入失败（{safe_exception_summary(exc)}），本场已停止写档；数据库采集继续。"
            # 原始消息可能含用户数据及签名链接，不让 diagnose 展开局部变量。
            logger.error(
                "danmaku_archive_failed: session={} raw/session_{}/danmaku.jsonl error={}",
                self.session_id,
                self.session_id,
                safe_exception_summary(exc),
            )


def _verify_archive(stream: BinaryIO, session_id: int) -> None:
    from app.db.session import get_session

    with get_session() as db:
        owner = verify_storage(db, session_id)
        physical_id = get_locations(db, session_id).source_session_id or session_id
        row = db.get(RecordingSession, session_id) if owner is None else None
    check_archive_header(stream, physical_id, owner, row.started_at if row else None)


def open_archive_snapshot(session_id: int) -> tuple[BinaryIO, int]:
    """Open a bounded snapshot ending at a complete JSONL line during live append."""
    path = archive_path(session_id)
    if not path.parent.is_dir():
        from app.db.session import get_session

        with get_session() as db:
            if db.get(AppSetting, f"{OWNER_PREFIX}{session_id}") is not None:
                raise OSError("已登记的弹幕存储位置不可用")
    stream = path.open("rb")
    try:
        _verify_archive(stream, session_id)
        stream.seek(0, 2)
        boundary = stream.tell()
        while boundary:
            start = max(0, boundary - 65536)
            stream.seek(start)
            tail = stream.read(boundary - start)
            newline = tail.rfind(b"\n")
            if newline >= 0:
                boundary = start + newline + 1
                break
            boundary = start
        stream.seek(0)
        return stream, boundary
    except (OSError, ValueError):
        stream.close()
        raise
