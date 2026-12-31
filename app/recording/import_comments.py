"""把本地弹幕或字幕文件规范化为相对于视频起点的文本事件。"""

from __future__ import annotations

import html
import io
import json
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import chain, islice
from pathlib import Path

from app.accelerators.dispatcher import normalize_comment_indexed, normalize_comment_rows
from app.core.http_limits import MAX_COMMENT_BYTES
from app.db.entities import DanmakuType
from app.recording.import_events import archive_rows, recorder_event

MAX_EVENTS = 300_000
_MAX_XML_DEPTH = 32
COMMENT_SUFFIXES = {".xml", ".json", ".jsonl", ".srt", ".ass"}
_Row = tuple[object, object, object, object]
_Weights = dict[int, tuple[str, float]]


@dataclass(frozen=True, slots=True)
class CommentEvent:
    """已校验的媒体相对时间与纯文本，不把字幕冒充 ASR 结果。"""

    offset_s: float
    text: str
    user: str | None = None
    msg_type: str = DanmakuType.DANMAKU
    value: float = 1.0


@dataclass(frozen=True)
class CommentReport:
    """预处理结果及明确丢弃的空白、越界事件数量。"""

    events: list[CommentEvent]
    empty_count: int
    outside_count: int

    def validate_range(self) -> None:
        """按本次导入的全部事件判断所选弹幕是否与视频匹配。"""
        if self.outside_count and not self.events:
            raise ValueError("所有非空事件均在视频时间范围外，请检查时间偏移或所选文件")


def _seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("时间必须是秒数或 HH:MM:SS.mmm")
    try:
        if isinstance(value, str) and ":" in value:
            match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d)(?:[.,](\d{1,3}))?", value.strip())
            if not match:
                raise ValueError("时间码无效")
            hours, minutes, seconds, fraction = match.groups()
            result = int(hours) * 3600 + int(minutes) * 60 + int(seconds) + float("0." + (fraction or "0"))
        else:
            result = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError("时间必须是有限秒数或 HH:MM:SS.mmm") from exc
    if not math.isfinite(result):
        raise ValueError("时间不能是 NaN 或无穷大")
    return result


def _decode(data: bytes) -> str:
    try:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return data.decode("utf-16")
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return data.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise ValueError("文本编码不支持，请保存为 UTF-8") from exc


def _xml(text: str, weights: _Weights) -> Iterator[_Row]:
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise ValueError("XML 不允许 DTD 或实体声明")
    index = 0
    stack: list[ET.Element] = []
    try:
        data = io.BytesIO(text.encode("utf-8"))
        for event, node in ET.iterparse(data, events=("start", "end"), parser=ET.XMLParser(encoding="utf-8")):
            if event == "start":
                if not stack and node.tag != "i":
                    raise ValueError('XML 必须采用 B 站 <i><d p="秒数,...">文本</d></i> 格式')
                if len(stack) >= _MAX_XML_DEPTH:
                    raise ValueError(f"XML 嵌套深度不得超过 {_MAX_XML_DEPTH} 层")
                if len(stack) == 2 and stack[1].tag in {"d", "sc", "gift", "guard"}:
                    raise ValueError("XML 弹幕条目不支持嵌套节点")
                stack.append(node)
                continue
            # 录播软件会在根节点内写入多层元数据，只接收根节点的直接弹幕子项。
            if len(stack) == 2 and node.tag == "d":
                offset = node.get("p", "").partition(",")[0]
                yield offset, None, node.text or "", node.get("user")
                index += 1
            elif len(stack) == 2 and node.tag in {"sc", "gift", "guard"}:
                content, user, kind, value = recorder_event(node)
                weights[index] = (kind, value)
                yield node.get("ts"), None, content, user
                index += 1
            stack.pop()
            if stack:
                stack[-1].remove(node)
            node.clear()
    except ET.ParseError as exc:
        raise ValueError("XML 格式无效") from exc


def _append(rows: list[_Row], row: _Row) -> None:
    if len(rows) >= MAX_EVENTS:
        raise ValueError(f"弹幕最多允许 {MAX_EVENTS} 条事件")
    rows.append(row)


def _json(text: str) -> list[tuple[object, object, object, object]]:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("JSON 格式无效") from exc
    if isinstance(data, dict):
        keys = [key for key in ("comments", "danmaku", "body") if key in data]
        if len(keys) != 1:
            raise ValueError("JSON 对象必须包含 comments、danmaku 或 body 数组之一")
        data = data[keys[0]]
    if not isinstance(data, list):
        raise ValueError("JSON 必须是事件数组")
    if len(data) > MAX_EVENTS:
        raise ValueError(f"弹幕最多允许 {MAX_EVENTS} 条事件")
    rows = []
    for index, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise ValueError(f"JSON 第 {index} 项必须是对象")
        times = [key for key in ("offset_s", "time", "from") if key in item]
        texts = [key for key in ("text", "content") if key in item]
        if len(times) != 1 or len(texts) != 1:
            raise ValueError(f"JSON 第 {index} 项需要唯一的 offset_s/time/from 和 text/content")
        _append(rows, (item[times[0]], item.get("to"), item[texts[0]], item.get("user")))
    return rows


def _srt(text: str) -> list[tuple[object, object, object, object]]:
    rows = []
    for index, block in enumerate(re.split(r"\n\s*\n", text.strip()), 1):
        lines = block.strip().splitlines()
        if lines and lines[0].strip().isdigit():
            lines.pop(0)
        if not lines or "-->" not in lines[0]:
            raise ValueError(f"SRT 第 {index} 段缺少时间范围")
        start, end = lines[0].split("-->", 1)
        _append(rows, (start.strip(), end.strip(), "\n".join(lines[1:]), None))
    return rows


def _ass(text: str) -> Iterator[_Row]:
    fields: dict[str, int] = {}
    in_events = False
    for line in chain.from_iterable(map(str.splitlines, io.StringIO(text))):
        line = line.strip()
        if line.startswith("["):
            in_events = line.casefold() == "[events]"
        if not in_events:
            continue
        key, separator, value = line.partition(":")
        if key.casefold() == "format" and separator:
            columns = [name.strip().casefold() for name in value.split(",")]
            fields = {name: i for i, name in enumerate(columns)}
            if not {"start", "end", "text"} <= fields.keys() or columns[-1] != "text" or len(fields) != len(columns):
                raise ValueError("ASS Events Format 需要 Start、End，且 Text 为最后一列")
        if key.casefold() != "dialogue" or not separator:
            continue
        values = value.split(",", len(fields) - 1) if fields else []
        if not fields or len(values) != len(fields):
            raise ValueError("ASS Dialogue 与 Format 不匹配")
        content = values[-1]
        # 矢量绘图不是弹幕文本，不能把坐标送入语义统计。
        if "{" in content:
            content = "" if re.search(r"\{[^}]*\\p[1-9]", content) else re.sub(r"\{[^}]*\}", "", content)
        content = content.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ")
        name = values[fields["name"]] if "name" in fields else None
        yield values[fields["start"]].strip(), values[fields["end"]].strip(), content, name
    if not fields:
        raise ValueError("ASS 缺少 Events Format")


def _rows(suffix: str, text: str, weights: _Weights) -> Iterator[_Row]:
    if suffix == ".xml":
        yield from _xml(text, weights)
    elif suffix == ".jsonl":
        for index, (point, content, user, kind, value) in enumerate(archive_rows(text)):
            if kind != DanmakuType.DANMAKU:
                weights[index] = (kind, value)
            yield point, None, content, user
    else:
        yield from {".json": _json, ".srt": _srt, ".ass": _ass}[suffix](text)


def preprocess_comments(path: Path, duration_s: float, *, offset_s: float = 0.0) -> CommentReport:
    """预处理单个独立视频的弹幕并校验时间范围。"""
    report = preprocess_comment_part(path, duration_s, offset_s=offset_s)
    report.validate_range()
    return report


def preprocess_comment_part(path: Path, duration_s: float, *, offset_s: float = 0.0) -> CommentReport:
    """限制输入大小并统一格式、时间、文本；保留真实重复弹幕及稳定顺序。"""
    if path.suffix.lower() not in COMMENT_SUFFIXES:
        raise ValueError("弹幕仅支持 XML、JSON、JSONL、SRT、ASS")
    if not math.isfinite(duration_s) or duration_s <= 0 or not math.isfinite(offset_s):
        raise ValueError("媒体时长或时间偏移无效")
    with path.open("rb") as stream:
        data = stream.read(MAX_COMMENT_BYTES + 1)
    if len(data) > MAX_COMMENT_BYTES:
        raise ValueError("弹幕文件不能超过 32 MiB")
    text = _decode(data).replace("\r\n", "\n").replace("\r", "\n")
    del data
    weights: _Weights = {}
    rows = _rows(path.suffix.lower(), text, weights)
    events: list[CommentEvent] = []
    empty = outside = 0
    first = 0
    while batch := list(islice(rows, min(1024, MAX_EVENTS - first + 1))):
        if first + len(batch) > MAX_EVENTS:
            raise ValueError(f"弹幕最多允许 {MAX_EVENTS} 条事件")
        result = _normalize_batch(batch, first, duration_s, offset_s, weights)
        events.extend(result.events)
        empty += result.empty_count
        outside += result.outside_count
        first += len(batch)
        weights.clear()
    events.sort(key=lambda event: event.offset_s)
    return CommentReport(events, empty, outside)


def _normalize_batch(
    rows: list[_Row], first: int, duration_s: float, offset_s: float, weights: _Weights | None = None
) -> CommentReport:
    if weights:
        indexed = normalize_comment_indexed(rows, duration_s, offset_s)
        if indexed is None:
            return _normalize_rows(rows, first, duration_s, offset_s, weights)
        accepted, empty, outside, pending, indices = indexed
        ready = [
            CommentEvent(*event, *weights.get(first + i, (DanmakuType.DANMAKU, 1.0)))
            for event, i in zip(accepted, indices, strict=True)
        ]
    else:
        normalized = normalize_comment_rows(rows, duration_s, offset_s)
        if normalized is None:
            return _normalize_rows(rows, first, duration_s, offset_s)
        accepted, empty, outside, pending = normalized
        ready = [CommentEvent(*event) for event in accepted]
    if not pending:
        return CommentReport(ready, empty, outside)
    events: list[CommentEvent] = []
    previous = 0
    for index, position in pending:
        events.extend(ready[previous:position])
        previous = position
        single = _normalize_rows([rows[index]], first + index, duration_s, offset_s, weights)
        events.extend(single.events)
        empty += single.empty_count
        outside += single.outside_count
    events.extend(ready[previous:])
    return CommentReport(events, empty, outside)


def _normalize_rows(
    rows: list[_Row], first: int, duration_s: float, offset_s: float, weights: _Weights | None = None
) -> CommentReport:
    events: list[CommentEvent] = []
    empty = outside = 0
    for index, (start, end, content, user) in enumerate(rows, first + 1):
        try:
            point = _seconds(start)
            if end is not None and _seconds(end) < point:
                raise ValueError("结束时间早于开始时间")
            if not isinstance(content, str) or (user is not None and not isinstance(user, str)):
                raise ValueError("文本和用户必须是字符串")
            if "<" in content:
                content = re.sub(r"<[^>]*>", "", content)
            if "&" in content:
                content = html.unescape(content)
            content = " ".join(content.split())
            if len(content) > 4000 or (user is not None and len(user) > 200):
                raise ValueError("单条文本不能超过 4000 字符，用户名不能超过 200 字符")
        except ValueError as exc:
            raise ValueError(f"第 {index} 条事件无效：{exc}") from exc
        point += offset_s
        if not content:
            empty += 1
        elif point < 0 or point >= duration_s:
            outside += 1
        else:
            weight = weights.get(index - 1, (DanmakuType.DANMAKU, 1.0)) if weights else (DanmakuType.DANMAKU, 1.0)
            events.append(CommentEvent(point, content, user.strip() or None if user else None, *weight))
    return CommentReport(events, empty, outside)
