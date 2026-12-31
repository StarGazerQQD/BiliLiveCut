from __future__ import annotations

import io
import json
import math
import subprocess
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from functools import lru_cache
from heapq import heappop, heappush
from itertools import islice
from pathlib import Path
from typing import TextIO
from uuid import uuid4
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from app.clipping.narrative import FPS, US, NarrativeError, NarrativeView, TimelineCue
from app.clipping.narrative_project import _INVALID_XML, _assets, project_reference, validate_sources
from app.core.config import settings
from app.core.process_control import run_cancellable
from app.recording.imports import _INPUT_FORMATS


@dataclass(frozen=True, slots=True)
class MediaInfo:
    """源文件使用实际媒体时长和画幅，工程使用独立的固定帧时钟。"""

    path: Path
    width: int
    height: int
    audio: bool
    duration_us: int
    transport_stream: bool

    @property
    def uri(self) -> str:
        """相对引用由数字编号及固定媒体后缀组成，无需解析为服务器地址。"""
        return self.path.as_uri() if self.path.is_absolute() else self.path.as_posix()


def inspect_media(view: NarrativeView, paths: dict[int, Path]) -> dict[int, MediaInfo]:
    """只探测已登记的本地媒体，拒绝播放列表与外部协议。"""
    validate_sources(view, paths)
    result = {}
    for key, path in paths.items():
        try:
            probe = run_cancellable(
                [
                    settings.ffprobe_path,
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-format_whitelist",
                    _INPUT_FORMATS,
                    "-show_entries",
                    "stream=codec_type,width,height,duration,start_time:format=duration,format_name,start_time",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                check=True,
                timeout=30,
            )
            data = json.loads(probe.stdout)
            streams = data["streams"]
            video = next(s for s in streams if s["codec_type"] == "video")
            width, height = int(video["width"]), int(video["height"])
            duration = video.get("duration")
            if duration in (None, "N/A", ""):
                seconds = float(data["format"]["duration"])
            else:
                seconds = float(duration)
                start, origin = video.get("start_time"), data["format"].get("start_time")
                if start not in (None, "", "N/A") and origin not in (None, "", "N/A"):
                    seconds += float(start) - float(origin)
            if not math.isfinite(seconds) or seconds <= 0 or min(width, height) <= 0:
                raise ValueError("素材媒体参数无效")
            result[key] = MediaInfo(
                path.resolve(),
                width,
                height,
                any(s["codec_type"] == "audio" for s in streams),
                round(seconds * US),
                "mpegts" in data["format"]["format_name"].split(","),
            )
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, StopIteration, TypeError) as exc:
            raise NarrativeError(f"分段 #{key} 的媒体信息无法确认") from exc
    for p in view.pieces:
        assert p.segment_id is not None
        if _us(p.source_in + p.sequence_out - p.sequence_in) > result[p.segment_id].duration_us + _us(1):
            raise NarrativeError(f"分段 #{p.segment_id} 的出点超过实际原片")
    return result


def _us(frame: int) -> int:
    return (frame * US + FPS // 2) // FPS


def _time(frame: int) -> str:
    return f"{frame}/{FPS}s"


def _clock(frame: int) -> str:
    seconds, ff = divmod(frame, FPS)
    minutes, ss = divmod(seconds, 60)
    hh, mm = divmod(minutes, 60)
    if hh >= 24:
        raise NarrativeError("EDL 的源时码或成片时码达到 24 小时，请分段导出")
    return f"{hh:02}:{mm:02}:{ss:02}:{ff:02}"


def _edl(view: NarrativeView, media: dict[int, MediaInfo]) -> str:
    reels = {key: f"R{index:07d}" for index, key in enumerate(media, 1)}
    rows = ["TITLE: BiliLiveCut", "FCM: NON-DROP FRAME", ""]
    for index, p in enumerate(view.pieces, 1):
        assert p.segment_id is not None
        src = media[p.segment_id]
        track = "AA/V" if src.audio else "V"
        clocks = " ".join(
            _clock(i)
            for i in (p.source_in, p.source_in + p.sequence_out - p.sequence_in, p.sequence_in, p.sequence_out)
        )
        rows.extend(
            [
                f"{index:03}  {reels[p.segment_id]} {track:<5} C        {clocks}",
                "* FROM CLIP NAME: " + " ".join(src.path.name.splitlines()),
                "* SOURCE FILE: " + src.uri,
                "",
            ]
        )
    return "\r\n".join(rows)


def _fit_sources(view: NarrativeView, media: dict[int, MediaInfo]) -> NarrativeView:
    """将允许的一帧尾差限制在实际素材内，所有交换格式共用修正后的时间轴。"""
    pieces = []
    starts = []
    cursor = 0
    for part in view.pieces:
        assert part.segment_id is not None
        available = media[part.segment_id].duration_us * FPS // US - part.source_in
        count = min(part.sequence_out - part.sequence_in, available)
        if count <= 0:
            raise NarrativeError(f"分段 #{part.segment_id} 的选区不足一帧")
        starts.append(part.sequence_in)
        pieces.append(part.model_copy(update={"sequence_in": cursor, "sequence_out": cursor + count}))
        cursor += count

    cues = []
    for cue in view.cues:
        index = bisect_right(starts, cue.start) - 1
        if index < 0:
            continue
        part = pieces[index]
        shift = part.sequence_in - starts[index]
        start = cue.start + shift
        if start >= part.sequence_out:
            continue
        end = min(cue.end + shift, part.sequence_out)
        cues.append(cue if not shift and end == cue.end else cue.model_copy(update={"start": start, "end": end}))
    return view.model_copy(update={"frames": cursor, "pieces": pieces, "cues": cues})


def _cues(view: NarrativeView) -> list[TimelineCue]:
    # 每个选段选取最密集的一秒普通弹幕，避免把礼物或醒目留言混入。
    density: dict[tuple[int, int], tuple[TimelineCue, int]] = {}
    result = []
    starts = [p.sequence_in for p in view.pieces]
    for cue in view.cues:
        if cue.kind != "interaction":
            result.append(cue)
            continue
        item = view.pieces[bisect_right(starts, cue.start) - 1].item
        key = item, cue.start // FPS
        initial, count = density.get(key, (cue, 0))
        density[key] = initial, count + 1
    peaks: dict[int, tuple[TimelineCue, int]] = {}
    for (item, _), (cue, count) in density.items():
        if item not in peaks or count > peaks[item][1]:
            peaks[item] = cue, count
    for cue, count in peaks.values():
        result.append(cue.model_copy(update={"text": f"弹幕峰值 {count} 条 · {cue.text[:72]}"}))
    return sorted(result, key=lambda c: (c.start, c.kind))


def _fcpxml(stream: TextIO, view: NarrativeView, media: dict[int, MediaInfo], cues: list[TimelineCue]) -> None:
    resources = ET.Element("resources")
    ET.SubElement(
        resources,
        "format",
        id="project",
        name="FFVideoFormat1080p30",
        frameDuration=_time(1),
        width="1920",
        height="1080",
    )
    for key, m in media.items():
        ET.SubElement(
            resources, "format", id=f"f{key}", width=str(m.width), height=str(m.height), frameDuration=_time(1)
        )
        asset = ET.SubElement(
            resources,
            "asset",
            id=f"r{key}",
            name=_INVALID_XML.sub("", m.path.name),
            format=f"f{key}",
            hasVideo="1",
            hasAudio=str(int(m.audio)),
            start="0s",
            duration=f"{m.duration_us}/{US}s",
        )
        ET.SubElement(asset, "media-rep", kind="original-media", src=m.uri)
    stream.write('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n<fcpxml version="1.10">')
    stream.write(ET.tostring(resources, encoding="unicode"))
    stream.write('<library><event name="BiliLiveCut"><project name="BiliLiveCut">')
    stream.write(f'<sequence format="project" duration="{_time(view.frames)}" tcStart="0s" tcFormat="NDF"><spine>')
    positions = [c.start for c in cues]
    for p in view.pieces:
        label = quoteattr(_INVALID_XML.sub("", view.draft.ranges[p.item].label))
        stream.write(
            f'<asset-clip ref="r{p.segment_id}" name={label} offset="{_time(p.sequence_in)}" '
            f'start="{_time(p.source_in)}" duration="{_time(p.sequence_out - p.sequence_in)}">'
        )
        bounds = range(bisect_right(positions, p.sequence_in - 1), bisect_right(positions, p.sequence_out - 1))
        for i in bounds:
            cue = cues[i]
            if cue.kind != "subtitle":
                continue
            start = _time(p.source_in + cue.start - p.sequence_in)
            text = escape(_INVALID_XML.sub("", cue.text))
            stream.write(
                f'<caption lane="1" offset="{start}" duration="{_time(cue.end - cue.start)}" role="iTT.zh">'
                f"<text><text-style>{text}</text-style></text></caption>"
            )
        for i in bounds:
            cue = cues[i]
            if cue.kind != "subtitle":
                start = _time(p.source_in + cue.start - p.sequence_in)
                value = quoteattr(_INVALID_XML.sub("", cue.text))
                stream.write(f'<marker start="{start}" duration="{_time(1)}" value={value} />')
        stream.write("</asset-clip>")
    stream.write("</spine></sequence></project></event></library></fcpxml>")


def _id() -> str:
    return str(uuid4()).upper()


def _member(archive: ZipFile, name: str, view: NarrativeView, cues: list[TimelineCue]) -> ZipInfo:
    # 长工程预留嵌套 JSON 转义、重叠轨道和素材引用空间，短工程仍使用普通 ZIP。
    member = ZipInfo(name)
    member.compress_type = archive.compression
    member.file_size = 65536 + len(view.pieces) * 65536 + sum(2048 + 16 * len(c.text) for c in cues)
    return member


def _array(stream: TextIO, rows: Iterable[object]) -> None:
    """分批编码 JSON 数组，由标准库转义所有动态内容。"""
    iterator = iter(rows)
    stream.write("[")
    separator = ""
    while batch := list(islice(iterator, 256)):
        stream.write(separator)
        stream.write(json.dumps(batch, separators=(",", ":"))[1:-1])
        separator = ","
    stream.write("]")


@lru_cache(maxsize=256)
def _styles(units: int) -> str:
    return json.dumps(
        [
            {
                "range": [0, units],
                "size": 8.0,
                "fill": {"content": {"solid": {"color": [1.0, 1.0, 1.0], "alpha": 1.0}}},
            }
        ]
    )


def _materials(cues: list[TimelineCue], prefix: str) -> Iterator[dict[str, object]]:
    encode = json.JSONEncoder(ensure_ascii=False).encode
    for i, cue in enumerate(cues):
        units = len(cue.text.encode("utf-16-le", errors="surrogatepass")) // 2
        content = '{"text":' + encode(cue.text) + ',"styles":' + _styles(units) + "}"
        yield dict(
            id=f"{prefix}{2 * i:08X}", type="text", content=content, text_color="#FFFFFF", font_size=8, alignment=1
        )


def _text_tracks(cues: list[TimelineCue], frames: int) -> list[list[int]]:
    """按开始时间释放轨道，优先复用最早建立的可用轨道。"""
    tracks: list[list[int]] = [[], []]
    free = [[0], [1]]
    busy: list[list[tuple[int, int]]] = [[], []]
    for i, cue in enumerate(cues):
        kind = 0 if cue.kind == "subtitle" else 1
        occupied, ready = busy[kind], free[kind]
        while occupied and occupied[0][0] <= cue.start:
            heappush(ready, heappop(occupied)[1])
        if ready:
            track = heappop(ready)
        else:
            track = len(tracks)
            tracks.append([])
        tracks[track].append(i)
        heappush(occupied, (cue.end if kind == 0 else min(frames, cue.start + FPS), track))
    return [t for t in tracks if t]


def _segments(cues: list[TimelineCue], track: list[int], frames: int, prefix: str) -> Iterator[dict[str, object]]:
    subtitle = cues[track[0]].kind == "subtitle"
    clip = dict(
        alpha=1.0,
        rotation=0.0,
        transform=dict(x=0.0, y=-0.75 if subtitle else 0.75),
        scale=dict(x=1.0, y=1.0),
        flip=dict(horizontal=False, vertical=False),
    )
    for i in track:
        cue = cues[i]
        start = _us(cue.start)
        end = _us(cue.end if subtitle else min(frames, cue.start + FPS))
        yield dict(
            id=f"{prefix}{2 * i + 1:08X}",
            material_id=f"{prefix}{2 * i:08X}",
            target_timerange=dict(start=start, duration=end - start),
            source_timerange=None,
            render_index=14001 if subtitle else 14002,
            visible=subtitle,
            extra_material_refs=[],
            clip=clip,
        )


def _jianying(archive: ZipFile, view: NarrativeView, media: dict[int, MediaInfo], cues: list[TimelineCue]) -> None:
    project = _id()
    videos = {
        key: dict(
            id=_id(),
            type="video",
            path=str(m.path) if m.path.is_absolute() else m.path.as_posix(),
            duration=m.duration_us,
            width=m.width,
            height=m.height,
            material_name=m.path.name,
            has_audio=m.audio,
            source=0,
        )
        for key, m in media.items()
    }
    video_segments = []
    for p in view.pieces:
        assert p.segment_id is not None
        target = _us(p.sequence_in)
        duration = min(_us(p.sequence_out) - target, media[p.segment_id].duration_us - _us(p.source_in))
        video_segments.append(
            dict(
                id=_id(),
                material_id=videos[p.segment_id]["id"],
                source_timerange=dict(start=_us(p.source_in), duration=duration),
                target_timerange=dict(start=target, duration=duration),
                render_index=0,
                speed=1.0,
                volume=1.0,
                extra_material_refs=[],
                visible=True,
            )
        )
    duration = _us(view.frames)
    data = dict(
        id=project,
        name="BiliLiveCut",
        version=360000,
        new_version="110.0.0",
        duration=duration,
        fps=FPS,
        canvas_config=dict(width=1920, height=1080, ratio="original"),
        config=dict(maintrack_adsorb=True),
    )
    meta = dict(
        draft_id=project,
        draft_name="BiliLiveCut",
        tm_duration=duration,
        draft_materials=[
            dict(
                type=0,
                value=[
                    dict(
                        id=v["id"],
                        file_Path=v["path"],
                        metetype="video",
                        duration=v["duration"],
                        width=v["width"],
                        height=v["height"],
                    )
                    for v in videos.values()
                ],
            )
        ],
    )
    # 同一草稿共用随机前缀，末八位用偶数标识素材、奇数标识片段。
    prefix = _id()[:-8]
    with (
        archive.open(_member(archive, "Jianying/draft_content.json", view, cues), "w") as output,
        io.TextIOWrapper(output, encoding="ascii", newline="") as stream,
    ):
        stream.write(json.dumps(data)[:-1] + ',"materials":{"videos":')
        _array(stream, videos.values())
        stream.write(',"audios":[],"texts":')
        _array(stream, _materials(cues, prefix))
        stream.write('},"tracks":[')
        defaults = dict(attribute=0, flag=0, is_default_name=False)
        separator = ""
        if video_segments:
            stream.write(json.dumps(dict(id=_id(), name="原片", type="video", segments=video_segments, **defaults)))
            separator = ","
        for track in _text_tracks(cues, view.frames):
            name = "字幕" if cues[track[0]].kind == "subtitle" else "剪辑点与弹幕峰值"
            header = dict(id=_id(), name=name, type="text", **defaults)
            stream.write(separator + json.dumps(header)[:-1] + ',"segments":')
            _array(stream, _segments(cues, track, view.frames, prefix))
            stream.write("}")
            separator = ","
        stream.write("]}")
    archive.writestr("Jianying/draft_meta_info.json", json.dumps(meta))


def _write_assets(archive: ZipFile, view: NarrativeView, media: dict[int, MediaInfo], cues: list[TimelineCue]) -> None:
    with (
        archive.open(_member(archive, "timeline.fcpxml", view, cues), "w") as output,
        io.TextIOWrapper(output, encoding="utf-8", newline="") as stream,
    ):
        _fcpxml(stream, view, media, cues)
    subtitles = view.model_copy(update={"cues": [c for c in cues if c.kind == "subtitle"]})
    archive.writestr("subtitles.srt", _INVALID_XML.sub("", _assets(subtitles)[0]))
    _jianying(archive, view, media, cues)


def editor_archive(view: NarrativeView, paths: dict[int, Path], *, desktop: bool = False) -> bytes:
    """按同一组原片和时间点生成可交给剪辑师的明文草稿及交换文件。"""
    media = {
        key: replace(item, path=project_reference(key, item.path, desktop=desktop))
        for key, item in inspect_media(view, paths).items()
    }
    view = _fit_sources(view, media)
    cues = _cues(view)
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("timeline.edl", _edl(view, media))
        _write_assets(archive, view, media, cues)
        archive.writestr("markers.json", json.dumps([c.model_dump() for c in cues if c.kind != "subtitle"]))
    return buffer.getvalue()
