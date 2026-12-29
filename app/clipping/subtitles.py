# ruff: noqa: D100
from __future__ import annotations

import re

from sqlmodel import Session, select

from app.accelerators.dispatcher import render_styled_subtitle_events
from app.analysis.speaker_turns import LABELS
from app.clipping.danmaku import _plain_text, _timestamp
from app.db.entities import SubtitleTemplate


def default_template(db: Session) -> SubtitleTemplate | None:
    """选择与渲染指纹对应的默认字幕模板。"""
    return db.exec(
        select(SubtitleTemplate).where(SubtitleTemplate.is_default == True).order_by(SubtitleTemplate.id)  # noqa: E712
    ).first()


def break_settings(template: SubtitleTemplate | None) -> tuple[int, int, int, int]:
    """返回每行字数、最短和最长显示毫秒数、断句间隔毫秒数。"""
    if template is None:
        return 14, 800, 5000, 200
    return template.max_chars_per_line, template.min_display_ms, template.max_display_ms, template.line_gap_ms


def validate_ass_color(value: str) -> str:
    """校验 ASS 颜色的十六进制及整数表示。"""
    if re.fullmatch(r"&[Hh][0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?&?", value):
        return value
    if re.fullmatch(r"-?[0-9]+", value) and -(2**31) <= int(value) <= 2**32 - 1:
        return value
    raise ValueError("ASS 颜色必须为 ABGR 十六进制或有效的颜色整数")


def validate_ass_text(value: str) -> str:
    """阻止样式列越界。"""
    if "," in value or "\r" in value or "\n" in value or "\0" in value:
        raise ValueError("ASS 样式名称和字体不能包含逗号或换行及空字符")
    return value


def ass_header(t: SubtitleTemplate) -> str:
    """按数据库字段生成 ASS 头，忽略导入时保留的原始样式文本。"""
    validate_ass_text(t.name)
    validate_ass_text(t.font_name)
    for color in (t.primary_color, t.secondary_color, t.outline_color, t.back_color):
        validate_ass_color(color)
    return (
        "[Script Info]\n"
        f"Title: {t.name}\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {t.play_res_x}\n"
        f"PlayResY: {t.play_res_y}\n"
        "WrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: {t.name},"
        f"{t.font_name},{t.font_size},{t.primary_color},{t.secondary_color},"
        f"{t.outline_color},{t.back_color},{t.bold},{t.italic},{t.underline},"
        f"{t.strikeout},{t.scale_x},{t.scale_y},{t.spacing},{t.angle:.1f},"
        f"{t.border_style},{t.outline:.1f},{t.shadow:.1f},{t.alignment},"
        f"{t.margin_l},{t.margin_r},{t.margin_v},{t.encoding}\n"
    )


def styled_subtitles(
    template: SubtitleTemplate, words: list[tuple[float, float, str]], duration: float, family: str
) -> str:
    """生成只含普通文本的剪辑相对字幕，禁止转写文本覆盖样式或增加事件。"""
    style = template.model_copy(update={"name": "Default", "font_name": family})
    events = render_styled_subtitle_events(words, *break_settings(template), duration_s=duration)
    if not events:
        return ""
    return (
        ass_header(style)
        + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        + events
    )


def _word_gap(previous: str, text: str) -> str:
    boundary = previous[-1:] + text[:1]
    return " " if len(boundary) == 2 and boundary.isascii() and boundary.isalnum() else ""


def karaoke_subtitles(
    template: SubtitleTemplate | None,
    entries: list[tuple[float, float, str]],
    timed: set[tuple[float, float, str]],
    duration: float,
    family: str,
    *,
    speakers: dict[tuple[float, float, str], str] | None = None,
    vertical: bool = True,
    highlight: bool = True,
) -> str:
    """逐词上色仅使用真实词起点，句级及估时条目单独按普通字幕显示。"""
    speakers = speakers or {}
    style = template or (
        SubtitleTemplate(name="Default", font_size=62, margin_v=240, outline=4, bold=-1)
        if vertical
        else SubtitleTemplate(name="Default")
    )
    style = style.model_copy(
        update={
            "name": "Default",
            "font_name": family,
            **({"play_res_x": 1080, "play_res_y": 1920} if vertical else {}),
            **({"primary_color": "&H005CE4FF", "secondary_color": "&H00FFFFFF"} if highlight else {}),
        }
    )
    limit, min_ms, max_ms, gap = break_settings(style)
    scale = rf"\fscx{style.scale_x}\fscy{style.scale_y}"
    pulse = rf"\fscx{round(style.scale_x * 1.12)}\fscy{round(style.scale_y * 1.12)}"
    if vertical:
        width = style.play_res_x - style.margin_l - style.margin_r - 2 * style.outline - style.shadow
        cell = (style.font_size + max(style.spacing, 0)) * style.scale_x / 100
        limit = min(limit, max(1, int(width / max(1, cell * (1.12 if highlight else 1)))))
    rows: list[list[tuple[float, float, str]]] = []
    length = 0
    previous = ""
    for entry in entries:
        start, end, raw = entry
        text = _plain_text(raw, truncate=False)
        separator = _word_gap(previous, text)
        if (
            not rows
            or entry not in timed
            or rows[-1][-1] not in timed
            or speakers.get(entry) != speakers.get(rows[-1][-1])
            or length + len(separator) + len(text) > limit
            or (start - rows[-1][-1][1]) * 1000 >= gap
            or (end - rows[-1][0][0]) * 1000 > max_ms
        ):
            rows.append([])
            role = speakers.get(entry)
            length = len(LABELS[role]) + 2 if role in LABELS else 0
            separator = ""
        rows[-1].append(entry)
        length += len(separator) + len(text)
        previous = text
    events = []
    # 同一百分秒开始的多行可同时显示，只有后一个不同的起点才能截断当前行。
    starts = list(dict.fromkeys(round(row[0][0] * 100) for row in rows))
    deadlines = dict(zip(starts, [*starts[1:], round(duration * 100)], strict=True)) if starts else {}
    for row in rows:
        start = round(row[0][0] * 100)
        end = min(round(duration * 100), deadlines[start], max(round(row[-1][1] * 100), start + round(min_ms / 10)))
        if end <= start:
            continue
        parts = []
        role = speakers.get(row[0])
        if role in LABELS:
            palette = (
                "53E7FF",
                "C6C6C6",
                "FFE68D",
                "FCACFF",
                "BDFFB3",
                "A4BFFF",
                "FFD8B5",
                "94FFF8",
                "A6D1FB",
                "F8CACF",
            )
            color = palette[list(LABELS).index(role)]
            parts.append(rf"{{\1c&H{color}&}}【{LABELS[role]}】")
            if highlight:
                parts.append(rf"{{\1c&H{style.primary_color[-6:]}&}}")
        previous = ""
        for j, word in enumerate(row):
            text = _plain_text(word[2], truncate=False)
            if highlight and word in timed:
                # 先复位缩放，避免空格与后续词继承前词的动画状态。
                parts.append(f"{{{scale}}}")
            parts.append(_word_gap(previous, text))
            if highlight and word in timed:
                # 绝对时间先量化后相减，避免逐词舍入引起整行漂移。
                onset = round(word[0] * 100)
                stop = round(row[j + 1][0] * 100) if j + 1 < len(row) else round(word[1] * 100)
                ticks = max(0, min(end, stop) - onset)
                t = max(0, onset - start) * 10
                parts.append(rf"{{\k{ticks}\t({t},{t + 60},{pulse})\t({t + 60},{t + 150},{scale})}}")
            if vertical and len(row) == 1:
                # 整句只有一份时间时只插入视觉换行，保留原始时轴。
                prefix = len(LABELS[role]) + 2 if role in LABELS else 0
                first = max(0, limit - prefix)
                text = r"\N".join([text[:first], *(text[k : k + limit] for k in range(first, len(text), limit))])
            parts.append(text)
            previous = text
        events.append(
            f"Dialogue: 0,{_timestamp(start / 100)},{_timestamp(end / 100)},Default,,0,0,0,,{''.join(parts)}\n"
        )
    if not events:
        return ""
    return (
        ass_header(style)
        + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        + "".join(events)
    )
