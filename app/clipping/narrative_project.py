# ruff: noqa: D100
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from app.accelerators import dispatcher
from app.clipping.narrative import FPS, NarrativeError, NarrativeView, TimelineCue
from app.recording.imports import VIDEO_SUFFIXES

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


def _assets(view: NarrativeView) -> tuple[str, str, list[tuple[str, str, bool]]]:
    if (
        dispatcher.get_backend() == "Rust"
        and 0 <= view.frames < 2**64
        and all(
            c.kind in {"subtitle", "interaction", "cut"} and 0 <= c.start < 2**64 and 0 <= c.end < 2**64
            for c in view.cues
        )
    ):
        try:
            return dispatcher.require_native_backend().render_shotcut_project_assets(
                [(c.kind, c.start, c.end, c.text) for c in view.cues], view.frames, FPS
            )
        except UnicodeEncodeError:
            return _reference_assets(view)
    return _reference_assets(view)


def _reference_assets(view: NarrativeView) -> tuple[str, str, list[tuple[str, str, bool]]]:
    return (
        _subtitles(view.cues, view.frames, interaction=False),
        _subtitles(view.cues, view.frames, interaction=True),
        [
            (_INVALID_XML.sub("", c.text), _clock(c.start, "."), c.kind == "cut")
            for c in view.cues
            if c.kind != "subtitle"
        ],
    )


def _marker_template(*, empty: bool) -> str:
    mark = ET.Element("properties", name="{index}")
    _prop(mark, "text", "" if empty else "{text}")
    _prop(mark, "start", "{clock}")
    _prop(mark, "end", "{clock}")
    _prop(mark, "color", "{color}")
    return ET.tostring(mark, encoding="unicode")


def _write_project(archive: ZipFile, root: ET.Element, marks: ET.Element, markers: list[tuple[str, str, bool]]) -> None:
    # 插入点是独立 XML 节点，用户文字经标准库转义，不会构成同名节点。
    if not markers:
        archive.writestr("timeline.mlt", ET.tostring(root, encoding="utf-8", xml_declaration=True))
        return
    anchor = ET.ProcessingInstruction("blc-markers")
    marks.append(anchor)
    head, token, tail = ET.tostring(root, encoding="utf-8", xml_declaration=True).partition(
        ET.tostring(anchor, encoding="utf-8")
    )
    if not token:
        raise NarrativeError("工程标记插入点缺失")
    template = _marker_template(empty=False)
    empty = _marker_template(empty=True)
    # 写入前按 UTF-8 与 XML 转义的最大展开长度预留 ZIP64，关闭成员时由标准库写入实际大小。
    member = ZipInfo("timeline.mlt")
    member.compress_type = archive.compression
    member.file_size = (
        len(head)
        + len(tail)
        + len(markers) * (len(template) + len(str(len(markers))))
        + sum(5 * len(body) + 2 * len(clock) for body, clock, _ in markers)
    )
    with archive.open(member, "w") as stream:
        stream.write(head)
        batch = bytearray()
        for index, (body, clock, cut) in enumerate(markers):
            row = (template if body else empty).format(
                index=index, text=escape(body), clock=clock, color="#3399ff" if cut else "#37aa77"
            )
            batch.extend(row.encode("utf-8"))
            if len(batch) >= 65536:
                stream.write(batch)
                batch.clear()
        stream.write(batch)
        stream.write(tail)


def validate_sources(view: NarrativeView, paths: dict[int, Path]) -> None:
    """导出或渲染之前核对每个区间的原片归属。"""
    if not view.pieces:
        raise NarrativeError("草稿中尚无可导出的片段")
    missing = {p.item + 1 for p in view.pieces if p.status != "located" or p.segment_id not in paths}
    if missing:
        raise NarrativeError("以下片段存在缺失或无法确认归属的原片：" + ", ".join(map(str, sorted(missing))))


def project_reference(segment: int, path: Path, *, desktop: bool) -> Path:
    """只有已确认的本机访问保留原片绝对路径。"""
    if desktop:
        return path.resolve()
    suffix = path.suffix.lower()
    return Path("media") / f"{segment}{suffix if suffix in VIDEO_SUFFIXES else ''}"


def export_project(view: NarrativeView, paths: dict[int, Path], *, desktop: bool = False) -> bytes:
    """生成直接引用原片的 Shotcut 工程及采用相同帧坐标的可编辑配套文件。"""
    validate_sources(view, paths)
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
        _prop(chain, "resource", project_reference(segment, path, desktop=desktop).as_posix())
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
    subtitles, danmaku, markers = _assets(view)
    ET.SubElement(tractor, "track", producer="background")
    ET.SubElement(tractor, "track", producer="video")
    mix = ET.SubElement(tractor, "transition")
    for name, value in {"a_track": "0", "b_track": "1", "mlt_service": "mix", "always_active": "1", "sum": "1"}.items():
        _prop(mix, name, value)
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
        _write_project(archive, root, marks, markers)
        archive.writestr("subtitles.srt", re.sub(r"[\ud800-\udfff]", "�", subtitles))
        archive.writestr("danmaku.srt", re.sub(r"[\ud800-\udfff]", "�", danmaku))
        # JSON 可无损保留孤立代理码点的转义形式，避免影响其他正常字符。
        timeline = json.dumps(view.model_dump(), ensure_ascii=False, indent=2)
        archive.writestr("timeline.json", timeline.encode("utf-8", "backslashreplace"))
    return out.getvalue()
