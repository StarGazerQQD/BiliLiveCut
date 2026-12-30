from __future__ import annotations

import io
import json
import math
import subprocess
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from app.clipping.narrative import FPS, US, NarrativeError, NarrativeView, TimelineCue
from app.clipping.narrative_project import _INVALID_XML, _subtitles, project_reference, validate_sources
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
                    "stream=codec_type,width,height,duration:format=duration,format_name",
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
            seconds = float(data["format"]["duration"] if duration in (None, "N/A", "") else duration)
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
        cues.append(cue.model_copy(update={"start": start, "end": end}))
    return view.model_copy(update={"frames": cursor, "pieces": pieces, "cues": cues})


def _cues(view: NarrativeView) -> list[TimelineCue]:
    # 每个选段选取最密集的一秒普通弹幕，避免把礼物或醒目留言混入。
    density: dict[tuple[int, int], list[TimelineCue]] = defaultdict(list)
    result = []
    starts = [p.sequence_in for p in view.pieces]
    for cue in view.cues:
        if cue.kind != "interaction":
            result.append(cue)
            continue
        item = view.pieces[bisect_right(starts, cue.start) - 1].item
        density[item, cue.start // FPS].append(cue)
    peaks: dict[int, list[TimelineCue]] = {}
    for (item, _), group in density.items():
        if len(group) > len(peaks.get(item, ())):
            peaks[item] = group
    for group in peaks.values():
        cue = group[0]
        result.append(cue.model_copy(update={"text": f"弹幕峰值 {len(group)} 条 · {cue.text[:72]}"}))
    return sorted(result, key=lambda c: (c.start, c.kind))


def _fcpxml(view: NarrativeView, media: dict[int, MediaInfo], cues: list[TimelineCue]) -> bytes:
    root = ET.Element("fcpxml", version="1.10")
    resources = ET.SubElement(root, "resources")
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
    project = ET.SubElement(
        ET.SubElement(ET.SubElement(root, "library"), "event", name="BiliLiveCut"), "project", name="BiliLiveCut"
    )
    spine = ET.SubElement(
        ET.SubElement(project, "sequence", format="project", duration=_time(view.frames), tcStart="0s", tcFormat="NDF"),
        "spine",
    )
    positions = [c.start for c in cues]
    for p in view.pieces:
        clip = ET.SubElement(
            spine,
            "asset-clip",
            ref=f"r{p.segment_id}",
            name=_INVALID_XML.sub("", view.draft.ranges[p.item].label),
            offset=_time(p.sequence_in),
            start=_time(p.source_in),
            duration=_time(p.sequence_out - p.sequence_in),
        )
        parts = cues[bisect_right(positions, p.sequence_in - 1) : bisect_right(positions, p.sequence_out - 1)]
        for cue in sorted(parts, key=lambda c: c.kind != "subtitle"):
            start = _time(p.source_in + cue.start - p.sequence_in)
            text = _INVALID_XML.sub("", cue.text)
            if cue.kind == "subtitle":
                caption = ET.SubElement(
                    clip, "caption", lane="1", offset=start, duration=_time(cue.end - cue.start), role="iTT.zh"
                )
                ET.SubElement(ET.SubElement(caption, "text"), "text-style").text = text
            else:
                ET.SubElement(clip, "marker", start=start, duration=_time(1), value=text)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + ET.tostring(root, encoding="utf-8")


def _id() -> str:
    return str(uuid4()).upper()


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
    tracks = []
    texts = []
    for kind, name in [("video", "原片"), ("text", "字幕"), ("text", "剪辑点与弹幕峰值")]:
        tracks.append(dict(id=_id(), name=name, type=kind, attribute=0, flag=0, is_default_name=False, segments=[]))
    for p in view.pieces:
        assert p.segment_id is not None
        target = _us(p.sequence_in)
        duration = min(_us(p.sequence_out) - target, media[p.segment_id].duration_us - _us(p.source_in))
        tracks[0]["segments"].append(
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
    for cue in cues:
        subtitle = cue.kind == "subtitle"
        index = 1 if subtitle else 2
        content = json.dumps(
            {
                "text": cue.text,
                "styles": [
                    {
                        "range": [0, len(cue.text.encode("utf-16-le", errors="surrogatepass")) // 2],
                        "size": 8.0,
                        "fill": {"content": {"solid": {"color": [1.0, 1.0, 1.0], "alpha": 1.0}}},
                    }
                ],
            },
            ensure_ascii=False,
        )
        mid = _id()
        texts.append(dict(id=mid, type="text", content=content, text_color="#FFFFFF", font_size=8, alignment=1))
        start = _us(cue.start)
        end = _us(cue.end if subtitle else min(view.frames, cue.start + FPS))
        # 同帧的标记、词与标点允许重叠，单独分轨，避免覆盖前一条。
        track = tracks[index]
        for candidate in [track, *[t for t in tracks[3:] if t["name"] == track["name"]]]:
            segments = candidate["segments"]
            if not segments or sum(segments[-1]["target_timerange"].values()) <= start:
                track = candidate
                break
        else:
            track = dict(track, id=_id(), segments=[])
            tracks.append(track)
        track["segments"].append(
            dict(
                id=_id(),
                material_id=mid,
                target_timerange=dict(start=start, duration=end - start),
                source_timerange=None,
                render_index=14000 + index,
                visible=subtitle,
                extra_material_refs=[],
                clip=dict(
                    alpha=1.0,
                    rotation=0.0,
                    transform=dict(x=0.0, y=-0.75 if subtitle else 0.75),
                    scale=dict(x=1.0, y=1.0),
                    flip=dict(horizontal=False, vertical=False),
                ),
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
        materials=dict(videos=list(videos.values()), texts=texts, audios=[]),
        tracks=[t for t in tracks if t["segments"]],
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
    for name, doc in (("draft_content", data), ("draft_meta_info", meta)):
        archive.writestr(f"Jianying/{name}.json", json.dumps(doc, ensure_ascii=True))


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
        archive.writestr("timeline.fcpxml", _fcpxml(view, media, cues))
        archive.writestr("subtitles.srt", _INVALID_XML.sub("", _subtitles(cues, view.frames, interaction=False)))
        archive.writestr("markers.json", json.dumps([c.model_dump() for c in cues if c.kind != "subtitle"]))
        _jianying(archive, view, media, cues)
    return buffer.getvalue()
