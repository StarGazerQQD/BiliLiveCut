# ruff: noqa: D100
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel

from app.accelerators.dispatcher import archive_receipts
from app.analysis.knowledge import stable_id
from app.analysis.source_history import SourceRevision
from app.analysis.transcript_windows import TranscriptWindowCache, full_text_precision
from app.analysis.transcription.timing import stored_sentences
from app.db.entities import RawSegment, Transcript
from app.plugins.live_source import DanmakuEvent
from app.recording.archive_reader import INDEX_ROWS, MAX_ARCHIVE_ROW_BYTES, ArchiveRecord, Broadcast, records
from app.recording.danmaku_archive import open_archive_snapshot
from app.recording.session_storage import ArchiveHeader
from app.recording.source_clocks import bilibili_clock
from app.sources.bilibili.messages import (
    DanmakuMessage,
    GiftMessage,
    GuardMessage,
    SuperChatMessage,
    parse_stream_message,
)

EventKind = Literal["chat", "sc", "guard", "gift", "speech"]


class Interaction(BaseModel):
    """原始观察或完整转写中的一句话。仅保存公开业务字段和原始定位坐标。"""

    id: str
    kind: EventKind
    text: str
    actor: str | None = None
    uid: str | None = None
    upstream: str | None = None
    source: Literal["archive", "database", "transcript"] = "archive"
    media_offset_at: AwareDatetime | None = None
    occurred: AwareDatetime | None = None
    until: AwareDatetime | None = None
    received: AwareDatetime | None = None
    record: int | None = None
    receipts: int = 1
    identity: Literal["platform", "observation", "conflict", "transcript"] = "observation"
    segment: int | None = None
    revision: str | None = None
    offset: int | None = None
    start: float | None = None
    end: float | None = None
    precision: Literal["point", "word", "sentence", "segment"] = "point"


def _identifier(value: object) -> str | None:
    if type(value) in (int, str):
        result = str(value).strip()
        if result and result != "0" and len(result) <= 200:
            return result
    return None


def _danmaku_id(raw: dict[str, object]) -> str | None:
    info = raw.get("info")
    if not isinstance(info, list) or not info or not isinstance(info[0], list) or len(info[0]) <= 15:
        return None
    metadata = info[0][15]
    extra = metadata.get("extra") if isinstance(metadata, dict) else None
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (ValueError, RecursionError):
            return None
    return _identifier(extra.get("id_str")) if isinstance(extra, dict) else None


def _event(row: ArchiveRecord) -> Interaction | None:
    if row.kind == "normalized":
        plugin = DanmakuEvent.model_validate(row.payload)
        return Interaction(
            id="",
            kind="chat",
            text=plugin.content,
            actor=plugin.user_name,
            uid=_identifier(plugin.user_id),
            upstream=_identifier(plugin.event_id),
            occurred=plugin.occurred_at,
        )
    if row.kind != "raw" or row.platform != "bilibili":
        return None
    raw = row.payload
    if "cmd" not in raw and isinstance(raw.get("data"), dict):
        raw = raw["data"]
    parsed = parse_stream_message(raw, include_medal=False)
    data = raw.get("data")
    payload = data if isinstance(data, dict) else {}
    if isinstance(parsed, DanmakuMessage):
        item = Interaction(
            id="",
            kind="chat",
            text=parsed.content,
            actor=parsed.user.name,
            uid=_identifier(parsed.user.uid),
            upstream=_danmaku_id(raw),
        )
    elif isinstance(parsed, SuperChatMessage):
        item = Interaction(
            id="",
            kind="sc",
            text=parsed.message or "",
            actor=parsed.user_info.name,
            uid=_identifier(parsed.user_info.uid),
            upstream=_identifier(payload.get("id")),
        )
    elif isinstance(parsed, GiftMessage):
        item = Interaction(
            id="",
            kind="gift",
            text=f"{parsed.gift_name or '礼物'} × {parsed.count}",
            actor=parsed.user_name,
            uid=_identifier(parsed.uid),
            upstream=_identifier(payload.get("tid")),
        )
    elif isinstance(parsed, GuardMessage):
        item = Interaction(
            id="",
            kind="guard",
            text=f"{parsed.gift_name or '上舰'} × {parsed.num}",
            actor=parsed.username,
            uid=_identifier(parsed.uid),
        )
    else:
        return None
    clock = bilibili_clock(raw)
    item.occurred = clock.occurred_at if clock else None
    return item


def archive_events(sid: int, origin: str, room: tuple[str, str] | None) -> dict[str, Interaction]:
    """按完整归档位置读取采样前的记录，有可靠单笔 ID 时才合并重投。"""
    stream, boundary = open_archive_snapshot(sid)
    result: dict[str, Interaction] = {}
    first_by_id: dict[tuple[EventKind, str], str] = {}
    batch: list[Interaction] = []
    batch_bytes = 0
    with stream:
        header = ArchiveHeader.model_validate_json(stream.readline(65536))
        if room != (header.platform, header.source_id):
            raise ValueError("弹幕档案与所登记的直播间不一致")

        def lines() -> Iterator[bytes]:
            remaining = boundary - stream.tell()
            while remaining > 0:
                line = stream.readline(min(remaining, MAX_ARCHIVE_ROW_BYTES + 1))
                yield line
                if not line.endswith(b"\n"):
                    break
                remaining -= len(line)

        for number, line, parsed_row in records(lines(), INDEX_ROWS):
            if not isinstance(line, bytes) or not line.endswith(b"\n"):
                raise ValueError("弹幕原档记录过长或不完整")
            row = parsed_row or ArchiveRecord.model_validate_json(line)
            if (row.session_id, row.platform, row.source_id) != (header.session_id, header.platform, header.source_id):
                raise ValueError("弹幕记录与原档头的场次或房间身份不同")
            if (
                row.kind == "session"
                and ArchiveHeader.model_validate_json(line).storage_identity != header.storage_identity
            ):
                raise ValueError("弹幕续写记录与原档头的存储身份不同")
            if isinstance(row, Broadcast):
                continue
            event = _event(row)
            if event is None:
                continue
            event.received, event.record = row.received_at, number
            batch.append(event)
            batch_bytes += len(line)
            if len(batch) >= 256 or batch_bytes >= 4 * 1024 * 1024:
                _merge_observations(batch, origin, result, first_by_id)
                batch.clear()
                batch_bytes = 0
        if batch:
            _merge_observations(batch, origin, result, first_by_id)
    return result


def _merge_observations(
    batch: list[Interaction],
    origin: str,
    result: dict[str, Interaction],
    first_by_id: dict[tuple[EventKind, str], str],
) -> None:
    """先合并批内重投，再按持久化签名跨批次判定冲突。"""
    signatures = [(e.kind, e.upstream or "", e.uid or "", e.text, str(e.occurred or "")) for e in batch]
    positions = archive_receipts(signatures) if any(e.upstream for e in batch) else ((i, 1) for i in range(len(batch)))
    for index, count in positions:
        event = batch[index]
        kind, _, uid, text, occurred = signatures[index]
        # 复用本次归档读取已有的首条记录，严格比较参与签名的字段（含原时区表示）。
        if event.upstream and (known := first_by_id.get((event.kind, event.upstream))) is not None:
            original = result[known]
            if (original.uid or "", original.text, str(original.occurred or "")) == (uid, text, occurred):
                original.receipts += count
                continue
        signature = stable_id(kind, uid, text, occurred)
        if event.upstream:
            key = stable_id(origin, event.kind, event.upstream, signature)
            first = first_by_id.setdefault((event.kind, event.upstream), key)
            event.identity = "platform" if first == key else "conflict"
            if first != key:
                result[first].identity = "conflict"
            if key in result:
                result[key].receipts += count
                continue
        else:
            assert event.received is not None and event.record is not None
            key = stable_id(origin, "observation", str(event.record), signature, event.received.isoformat())
        event.id, event.receipts = key, count
        result[key] = event


def speech_events(
    segment: RawSegment, transcript: Transcript, revision: SourceRevision, origin: str
) -> Iterator[Interaction]:
    """保留完整正文中的每句，只有与正文一致的引擎时间能细化整段坐标。"""
    if not revision.text or revision.kind == "withdrawn":
        return
    body = revision.text
    sentences = stored_sentences(transcript.auxiliary_json)
    length = segment.duration_s
    cache = TranscriptWindowCache()
    precision = full_text_precision(body, revision.words_json, sentences, 0, length, word_cache=cache)
    tokens: list[tuple[str, float, float]] = []
    if precision == "word" and length:
        # 精度只看完整词，定位仍检查所有相交词，越界时保留原有降级规则。
        index = cache.get(revision.words_json)
        tokens = [index.words[i] for i in index.indices(0, length, length)]
    elif precision == "sentence":
        tokens = [(s["text"], s["start"], s["end"]) for s in sentences]
    starts: dict[int, float] = {}
    ends: dict[int, float] = {}
    pos = 0
    previous = 0.0
    for token, begin, finish in tokens:
        if length is None or not (previous <= begin <= finish <= length):
            starts.clear()
            ends.clear()
            break
        starts[pos] = begin
        pos += len("".join(token.split()))
        ends[pos] = previous = finish
    stamp = segment.start_ts
    if stamp is not None:
        stamp = stamp.replace(tzinfo=stamp.tzinfo or UTC)
    pos = 0
    for index, match in enumerate(re.finditer(r"[^。！？!?\n]+[。！？!?]*|[。！？!?]+", body)):
        sentence = match.group()
        start = starts.get(pos)
        pos += len("".join(sentence.split()))
        end = ends.get(pos)
        timing: Literal["word", "sentence", "segment"] = "segment"
        if start is not None and end is not None and end > start and precision in ("word", "sentence"):
            timing = precision
        else:
            start = end = None
        if sentence.strip():
            yield Interaction(
                id=stable_id(origin, "speech", revision.id, str(index)),
                kind="speech",
                text=sentence.strip(),
                source="transcript",
                segment=revision.address.segment,
                revision=revision.id,
                offset=index,
                start=start,
                end=end,
                occurred=stamp + timedelta(seconds=start or 0) if stamp else None,
                identity="transcript",
                precision=timing,
                until=stamp + timedelta(seconds=end if end is not None else length)
                if stamp and (end is not None or length)
                else None,
            )
