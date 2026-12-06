# ruff: noqa: D100
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from app.clipping.narrative import FPS, NarrativeError, NarrativeView, TimelineCue

_INVALID_XML = re.compile(r"[^\x09\x0A\x0D\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]")


def _prop(node: ET.Element, name: str, value: str) -> None:
    ET.SubElement(node, "property", name=name).text = _INVALID_XML.sub("", value)


def _clock(pos: int, separator: str = ",") -> str:
    seconds, ms = divmod((pos * 1000 + FPS // 2) // FPS, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}{separator}{ms:03}"


def _subtitles(cues: list[TimelineCue], frames: int, *, interaction: bool) -> str:
    blocks = []
    for cue in cues:
        if cue.kind != ("interaction" if interaction else "subtitle"):
            continue
        end = min(frames, cue.start + FPS) if interaction else cue.end
        if end > cue.start:
            body = "\n".join(line.strip() for line in cue.text.splitlines() if line.strip())
            if body:
                blocks.append(f"{len(blocks) + 1}\n{_clock(cue.start)} --> {_clock(end)}\n{body}\n")
    return "\n".join(blocks)


def export_project(view: NarrativeView, paths: dict[int, Path]) -> bytes:
    """生成直接引用原片的 Shotcut 工程及采用相同帧坐标的可编辑配套文件。"""
    if not view.pieces:
        raise NarrativeError("草稿中尚无可导出的片段")
    missing = {p.item + 1 for p in view.pieces if p.status != "located" or p.segment_id not in paths}
    if missing:
        raise NarrativeError("以下片段存在缺失或无法确认归属的原片：" + ", ".join(map(str, sorted(missing))))
    root = ET.Element("mlt", {"title": "BiliLiveCut", "producer": "main_bin", "version": "7.0.0"})
    ET.SubElement(
        root,
        "profile",
        description="HD 1080p30",
        width="1920",
        height="1080",
        progressive="1",
        sample_aspect_num="1",
        sample_aspect_den="1",
        display_aspect_num="16",
        display_aspect_den="9",
        frame_rate_num=str(FPS),
        frame_rate_den="1",
        colorspace="709",
    )
    for segment, path in paths.items():
        chain = ET.SubElement(root, "chain", id=f"src{segment}")
        _prop(chain, "resource", path.resolve().as_posix())
        _prop(chain, "mlt_service", "avformat")
    bin_node = ET.SubElement(root, "playlist", id="main_bin")
    _prop(bin_node, "xml_retain", "1")
    for segment in paths:
        ET.SubElement(bin_node, "entry", producer=f"src{segment}")
    black = ET.SubElement(root, "producer", id="black", out=str(view.frames - 1))
    _prop(black, "length", str(view.frames))
    _prop(black, "resource", "0")
    _prop(black, "mlt_service", "color")
    background = ET.SubElement(root, "playlist", id="background")
    ET.SubElement(background, "entry", {"producer": "black", "in": "0", "out": str(view.frames - 1)})
    track = ET.SubElement(root, "playlist", id="video")
    _prop(track, "shotcut:video", "1")
    _prop(track, "shotcut:name", "原片")
    for p in view.pieces:
        ET.SubElement(
            track,
            "entry",
            {
                "producer": f"src{p.segment_id}",
                "in": str(p.source_in),
                "out": str(p.source_in + p.sequence_out - p.sequence_in - 1),
            },
        )
    tractor = ET.SubElement(root, "tractor", id="timeline", out=str(view.frames - 1))
    _prop(tractor, "shotcut", "1")
    marks = ET.SubElement(tractor, "properties", name="shotcut:markers")
    for i, cue in enumerate(c for c in view.cues if c.kind != "subtitle"):
        mark = ET.SubElement(marks, "properties", name=str(i))
        _prop(mark, "text", cue.text)
        _prop(mark, "start", _clock(cue.start, "."))
        _prop(mark, "end", _clock(cue.start, "."))
        _prop(mark, "color", "#3399ff" if cue.kind == "cut" else "#37aa77")
    ET.SubElement(tractor, "track", producer="background")
    ET.SubElement(tractor, "track", producer="video")
    mix = ET.SubElement(tractor, "transition")
    for name, value in {"a_track": "0", "b_track": "1", "mlt_service": "mix", "always_active": "1", "sum": "1"}.items():
        _prop(mix, name, value)
    subtitles = _subtitles(view.cues, view.frames, interaction=False)
    danmaku = _subtitles(view.cues, view.frames, interaction=True)
    for name, body in [("字幕", subtitles), ("弹幕", danmaku)]:
        if body:
            feed = ET.SubElement(tractor, "filter")
            for key, value in {
                "mlt_service": "subtitle_feed",
                "feed": name,
                "lang": "und",
                "shotcut:hidden": "1",
                "text": body,
            }.items():
                _prop(feed, key, value)
    out = io.BytesIO()
    with ZipFile(out, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("timeline.mlt", ET.tostring(root, encoding="utf-8", xml_declaration=True))
        archive.writestr("subtitles.srt", subtitles)
        archive.writestr("danmaku.srt", danmaku)
        archive.writestr("timeline.json", json.dumps(view.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return out.getvalue()
