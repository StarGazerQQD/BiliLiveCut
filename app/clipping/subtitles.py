# ruff: noqa: D100
from __future__ import annotations

import re
import unicodedata

from sqlmodel import Session, select

from app.accelerators.dispatcher import group_subtitle_rows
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


def _timestamp(ticks: int) -> str:
    hours, remainder = divmod(ticks, 360000)
    minutes, remainder = divmod(remainder, 6000)
    seconds, fraction = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{fraction:02d}"


def styled_subtitles(
    template: SubtitleTemplate, words: list[tuple[float, float, str]], duration: float, family: str
) -> str:
    """生成只含普通文本的剪辑相对字幕，禁止转写文本覆盖样式或增加事件。"""
    style = template.model_copy(update={"name": "Default", "font_name": family})
    events: list[str] = []
    escapes = str.maketrans({"\\": "＼", "{": "｛", "}": "｝"})
    for start, end, text in group_subtitle_rows(words, *break_settings(template), duration_s=duration):
        left, right = round(start * 100), round(end * 100)
        text = " ".join(text.split()).translate(escapes)
        text = "".join(c for c in text if not unicodedata.category(c).startswith("C"))
        if text and right > left:
            events.append(f"Dialogue: 0,{_timestamp(left)},{_timestamp(right)},Default,,0,0,0,,{text}\n")
    if not events:
        return ""
    return (
        ass_header(style)
        + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        + "".join(events)
    )
