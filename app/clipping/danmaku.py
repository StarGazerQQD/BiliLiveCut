"""把场次普通弹幕转换为有界、无外部指令的剪辑相对 ASS。"""

from __future__ import annotations

import math
import re
import unicodedata
from array import array
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loguru import logger
from sqlalchemy import func
from sqlmodel import Session, select

from app.accelerators.dispatcher import render_danmaku_ass_content
from app.analysis.source_policy import session_danmaku_lag_s
from app.clipping.models import ClipOptions
from app.db.entities import Danmaku, DanmakuType
from app.db.session import get_session

# 输入按时间稳定排序并限量；每条只读取有限文本，密集场次也不会无限分配内存。
_MAX_EVENTS = 20000
_MAX_TEXT = 120


def _plain_text(value: str | None, *, truncate: bool = True) -> str:
    if not value:
        return ""
    value = " ".join(value.split())
    value = "".join(char for char in value if not unicodedata.category(char).startswith("C"))
    # ASS 的反斜杠、花括号全部作为普通可见字符显示，禁止覆盖样式、绘图和换行注入。
    value = value.translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝"}))
    return value if not truncate or len(value) <= _MAX_TEXT else value[: _MAX_TEXT - 1] + "…"


def _timestamp(seconds: float) -> str:
    ticks = max(0, round(seconds * 100))
    hours, remainder = divmod(ticks, 360000)
    minutes, remainder = divmod(remainder, 6000)
    seconds_int, centiseconds = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{seconds_int:02d}.{centiseconds:02d}"


def _validate(options: ClipOptions, duration: float, width: int, height: int) -> None:
    """直接传入 ClipOptions 的调用也必须经过与设置中心一致的安全边界。"""
    if not math.isfinite(duration) or not 0 < duration <= 900:
        raise ValueError("弹幕剪辑时长必须在 0~900 秒内")
    if not 1 <= width <= 16384 or not 1 <= height <= 16384:
        raise ValueError("弹幕烧录需要有效的画面分辨率")
    if options.danmaku_mode not in {"scroll", "top", "bottom"}:
        raise ValueError("弹幕模式无效")
    if not 12 <= options.danmaku_font_size <= 120 or not 1 <= options.danmaku_max_lines <= 20:
        raise ValueError("弹幕字号或行数超出范围")
    if re.fullmatch(r"[0-9A-Fa-f]{6}", options.danmaku_color) is None:
        raise ValueError("弹幕颜色必须是六位 RGB 十六进制值")
    if not math.isfinite(options.danmaku_opacity) or not 0 <= options.danmaku_opacity <= 1:
        raise ValueError("弹幕不透明度必须在 0~1 之间")
    if not math.isfinite(options.danmaku_duration_s) or not 2 <= options.danmaku_duration_s <= 20:
        raise ValueError("弹幕显示时长必须在 2~20 秒之间")


def render_danmaku_rows(
    db: Session,
    session_id: int,
    start_ts: datetime,
    duration: float,
    lifetime: float,
) -> tuple[float, list[tuple[datetime, str | None]]]:
    """渲染和恢复指纹共用有界输入，保持同一延迟、窗口及文本截断。"""
    lag = session_danmaku_lag_s(session_id, db)
    if not math.isfinite(lag):
        raise ValueError("场次弹幕延迟必须是有限秒数")
    start = start_ts if start_ts.tzinfo is None else start_ts.astimezone(UTC).replace(tzinfo=None)
    left = start + timedelta(seconds=lag - lifetime)
    right = start + timedelta(seconds=lag + duration)
    rows = db.exec(
        select(Danmaku.ts, func.substr(Danmaku.content, 1, 512))
        .where(
            Danmaku.session_id == session_id,
            Danmaku.msg_type == DanmakuType.DANMAKU,
            Danmaku.ts > left,
            Danmaku.ts < right,
        )
        .order_by(Danmaku.ts, Danmaku.id)
        .limit(_MAX_EVENTS + 1)
    ).all()
    if len(rows) > _MAX_EVENTS:
        logger.warning("弹幕烧录 session={} 窗口超过 {} 条，仅处理最早的普通弹幕", session_id, _MAX_EVENTS)
    return lag, [(timestamp, content) for timestamp, content in rows[:_MAX_EVENTS]]


def write_danmaku_ass(
    session_id: int,
    start_ts: datetime,
    duration: float,
    width: int,
    height: int,
    options: ClipOptions,
    output: Path,
) -> Path | None:
    """生成弹幕侧车；缺失、关闭或透明时返回 None，不改变弹幕采集证据。

    时间使用场次冻结的接收延迟，保留剪辑开始前仍在屏幕内的弹幕及滚动位置。
    优先使用空行，滚动弹幕按轨迹间距复用同一行，固定弹幕等待离场。底部 20% 留给字幕。
    """
    if not options.danmaku:
        return None
    _validate(options, duration, width, height)
    if options.danmaku_opacity == 0:
        return None
    start = start_ts if start_ts.tzinfo is None else start_ts.astimezone(UTC).replace(tzinfo=None)
    lifetime = options.danmaku_duration_s
    with get_session() as db:
        lag, rows = render_danmaku_rows(db, session_id, start_ts, duration, lifetime)
    if not rows:
        return None

    offsets_s = array("d")
    texts: list[str | None] = []
    for received_at, content in rows:
        offsets_s.append((received_at - start).total_seconds() - lag)
        texts.append(content)

    rendered = render_danmaku_ass_content(
        offsets_s,
        texts,
        duration,
        width,
        height,
        options.danmaku_mode,
        options.danmaku_font_size,
        options.danmaku_max_lines,
        options.danmaku_color,
        options.danmaku_opacity,
        lifetime,
        _MAX_TEXT,
    )
    if rendered is None:
        return None
    output.write_text(rendered, encoding="utf-8")
    return output
