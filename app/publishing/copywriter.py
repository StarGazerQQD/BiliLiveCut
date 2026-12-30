"""文案生成。

为成品切片生成标题 / 简介 / 标签 / 封面建议 / 发布时间建议 / 是否值得发布。

* 优先调用大模型(通过 OpenAI 兼容协议对接 DeepSeek/通义/Kimi/GLM 等);
* 未配置 LLM 时回退到**基于转写与关键词的规则文案**,保证流程不中断;
* 根据直播间审核模式(manual/semi/auto)决定成品状态,并在进入 ``ready`` 时
  把元数据导出到 ``storage/ready_to_upload``,供阶段5 的上传模块消费。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from loguru import logger
from sqlmodel import select

from app.analysis import llm as llm_mod
from app.analysis._review_preferences import copy_examples
from app.analysis.keywords import match_keywords
from app.analysis.transcript_windows import extract_transcript_window
from app.analysis.transcription.content import refined_transcript_text
from app.analysis.transcription.timing import stored_sentences
from app.core.cancellation import check_shutdown
from app.core.config import settings
from app.core.paths import session_upload_dir
from app.core.runtime_settings import configured_task
from app.db.candidate_origin import is_chronicle_key
from app.db.entities import (
    ClipStatus,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RawSegment,
    RecordingSession,
    Transcript,
)
from app.db.session import get_session
from app.recording.source_location import SegmentCoverage

if TYPE_CHECKING:
    from app.pipeline.lease import TaskLease


@dataclass(slots=True)
class Copy:
    """一条文案。

    :param title: 标题。
    :param description: 简介。
    :param tags: 标签列表。
    :param cover_suggestion: 封面建议。
    :param publish_suggestion: 发布时间/是否值得发布的综合建议文本。
    :param worth_publishing: 是否值得发布。
    """

    title: str
    description: str
    tags: list[str]
    cover_suggestion: str
    publish_suggestion: str
    worth_publishing: bool


_COPY_PROMPT = """你是一名 Bilibili 资深短视频运营。下面是一个直播切片的转写内容,\
请为它生成投稿文案。要求:标题吸引人但不浮夸失真、不做标题党;贴合 B 站社区调性;\
简介 1-3 句概括看点;标签 4-8 个;并判断是否值得发布。切片转写已经按最终成片时间范围裁剪,\
是文案内容的唯一事实来源;高光理由可能来自更宽的评分窗口,如有冲突必须忽略高光理由。

切片转写:
{text}

高光理由参考:{reason}
{trend_block}
请只输出 JSON,格式:
{{"title": "标题(最多{title_limit}字)", "description": "简介(最多{desc_limit}字)", "tags": ["标签1","标签2"], \
"cover_suggestion": "封面建议", "publish_suggestion": "发布时间或频道建议", \
"worth_publishing": true/false}}"""


def _trend_block() -> str:
    """构造注入到文案 prompt 的"近期网感参考"段落(未启用时为空)。

    :returns: 提示词片段;资料库未启用或为空时返回空串。
    """
    if not settings.trend_enabled:
        return ""
    try:
        from app.trends import store as trend_store

        ref = trend_store.style_reference(days=settings.trend_match_days)
    except Exception as exc:  # noqa: BLE001 — 参考缺失不应影响文案生成
        logger.warning("获取网感参考失败: {}", exc)
        return ""
    titles, tags = ref.get("titles") or [], ref.get("tags") or []
    if not titles and not tags:
        return ""
    return (
        "\n近期网感参考(可借鉴热门表达与标签风格,但不要生硬套用、不要标题党):\n"
        f"- 热门标题示例:{' / '.join(titles[:6])}\n"
        f"- 热门标签:{' '.join(tags[:12])}\n"
    )


def gather_clip_text(candidate_id: int) -> tuple[str, str]:
    """汇总候选最终时间窗内的转写文本与高光理由。

    :param candidate_id: ``highlight_candidates`` 主键。
    :returns: ``(text, reason)``。
    :raises ValueError: 候选不存在时。
    """
    with get_session() as db:
        cand = db.get(HighlightCandidate, candidate_id)
        if cand is None:
            raise ValueError(f"候选不存在: id={candidate_id}")
        if is_chronicle_key(cand.dedup_hash):
            raise ValueError("编年史包含手选片段，不能按首段生成单片文案")
        reason = cand.reason or ""
        session_id = cand.session_id
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
        if event is None:
            raise ValueError(f"候选数据不完整：缺少审核事件 candidate_id={candidate_id}")
        start_ts = event.adjusted_start_ts or cand.start_ts
        end_ts = event.adjusted_end_ts or cand.end_ts

        segments = db.exec(select(RawSegment).where(RawSegment.session_id == session_id)).all()
        media = SegmentCoverage(session_id, segments, start_ts)
        location = media.locate(
            "copy", start_ts, end_ts, time_basis="candidate_window", owner=event.segment_id, allow_media=False
        )
        sections = media.sections(location)
        seg_ids = {section.segment.id for section in sections}
        rows = db.exec(
            select(Transcript).where(Transcript.segment_id.in_(seg_ids))  # type: ignore[attr-defined]
        ).all()
    by_seg = {t.segment_id: t for t in rows}
    texts: list[str] = []
    for section in sections:
        transcript = by_seg.get(section.segment.id)
        if transcript is None:
            continue
        window = extract_transcript_window(
            transcript.final_text,
            transcript.words_json,
            semantic_text=refined_transcript_text(transcript),
            sentences=stored_sentences(transcript.auxiliary_json),
            start_s=section.start_s,
            end_s=section.end_s,
            duration_s=section.file_duration,
            whole_words_only=True,
        )
        if window.text:
            texts.append(window.text)
    return "\n".join(texts).strip(), reason


def _llm_copy(text: str, reason: str, *, feedback_session: int | None = None) -> Copy | None:
    """调用 LLM 生成文案;不可用或解析失败返回 ``None``。

    :param text: 切片转写文本。
    :param reason: 高光理由。
    :returns: :class:`Copy` 或 ``None``。
    """
    raw = llm_mod.call_text(
        _COPY_PROMPT.format(
            text=text or "(无转写)",
            reason=reason or "无",
            trend_block=_trend_block(),
            title_limit=settings.title_max_len,
            desc_limit=settings.desc_max_len,
        ),
        capability="copywriting",
        **({"private_context": partial(copy_examples, feedback_session)} if feedback_session is not None else {}),
    )
    if raw is None:
        return None
    data = llm_mod.extract_json(raw)
    if data is None:
        logger.warning("文案模型输出无法解析，规则文案需人工审核")
        draft = _fallback_copy(text, reason)
        draft.worth_publishing = False
        return draft

    def field(key: str) -> str:
        value = data.get(key)
        return value.strip() if isinstance(value, str) else ""

    title = field("title")[: settings.title_max_len]
    description = field("description")[: settings.desc_max_len]
    decision = data.get("worth_publishing")
    approved = decision is True or (isinstance(decision, str) and decision.strip().casefold() == "true")
    tags = data.get("tags") or []
    if not isinstance(tags, list):
        tags = []
    return Copy(
        title=title,
        description=description,
        tags=[t.strip() for t in tags if isinstance(t, str) and t.strip()][:10],
        cover_suggestion=field("cover_suggestion"),
        publish_suggestion=field("publish_suggestion"),
        worth_publishing=approved and bool(title and description),
    )


def _fallback_copy(text: str, reason: str) -> Copy:
    """无 LLM 时基于转写与关键词的规则文案。

    :param text: 切片转写文本。
    :param reason: 高光理由。
    :returns: :class:`Copy`。
    """
    _, hits = match_keywords(text)
    # 标题:优先用命中关键词点题,否则取转写开头。
    if hits:
        title = f"直播名场面:{' '.join(hits[:2])}"
    else:
        snippet = text[:18].strip()
        title = f"直播高光时刻:{snippet}" if snippet else "直播高光切片"
    description = (text[:120].strip() or "直播精彩片段切片。") + "\n#直播切片 #录播"
    # 无 LLM 时,借用资料库中与本片段相关的近期热门词补充标签。
    trend_tags: list[str] = []
    if settings.trend_enabled:
        try:
            from app.trends import store as trend_store

            _, trend_tags = trend_store.match_text(text, days=settings.trend_match_days)
        except Exception as exc:  # noqa: BLE001 — 参考缺失不影响回退文案
            logger.warning("回退文案获取网感标签失败: {}", exc)
    tags = list(dict.fromkeys(hits + trend_tags[:4] + ["直播切片", "录播", "高光时刻"]))[:8]
    return Copy(
        title=title[: settings.title_max_len],
        description=description[: settings.desc_max_len],
        tags=tags,
        cover_suggestion="选用情绪最强烈的一帧,可加大字标题。",
        publish_suggestion="建议晚间 20:00-23:00 发布。",
        worth_publishing=True,
    )


def prepare_copy(clip: FinalClip) -> FinalClip:
    """为未发布或已有成片计算文案，不写入正式结果。"""
    with get_session() as db:
        candidate_id = clip.candidate_id
        cand = db.get(HighlightCandidate, candidate_id)
        session = db.get(RecordingSession, cand.session_id) if cand else None
        room = db.get(LiveRoom, session.room_id) if session else None
        # 使用新版 auto_* 独立开关。
        auto_approve = room.auto_approve if room else False
        auto_approve_threshold = room.auto_approve_threshold if room else settings.highlight_auto_approve_threshold
        score = cand.highlight_score if cand else 0.0

    text, reason = gather_clip_text(candidate_id)
    options = {"feedback_session": cand.session_id} if cand and settings.editorial_room_feedback_enabled else {}
    copy = _llm_copy(text, reason, **options) or _fallback_copy(text, reason)

    clip.title = copy.title
    clip.description = copy.description
    clip.tags_json = json.dumps(copy.tags, ensure_ascii=False)
    clip.publish_suggestion = (
        f"{copy.publish_suggestion} | 封面:{copy.cover_suggestion} | 值得发布:{copy.worth_publishing}"
    )
    clip.status = _decide_status(auto_approve, auto_approve_threshold, score, copy.worth_publishing)
    return clip


@configured_task
def generate_copy(clip_id: int, *, task_lease: TaskLease | None = None) -> FinalClip:
    """为已经发布的成片单独生成文案，提交时复验租约与输入。"""
    from app.clipping.drafts import input_fingerprint

    with get_session() as db:
        clip = db.get(FinalClip, clip_id)
        if clip is None:
            raise ValueError(f"切片不存在: id={clip_id}")
        fingerprint = input_fingerprint(db, clip.candidate_id)
        original = clip.model_dump(mode="json")
    prepared = prepare_copy(clip)

    with get_session() as db:
        if task_lease is not None:
            from app.pipeline.lease import require_current_lease

            require_current_lease(db, task_lease)
        else:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        clip = db.get(FinalClip, clip_id)
        if (
            clip is None
            or clip.model_dump(mode="json") != original
            or input_fingerprint(db, clip.candidate_id) != fingerprint
        ):
            raise ValueError("成片或审核输入已改变，拒绝保存迟到文案")
        check_shutdown()
        for name in ("title", "description", "tags_json", "publish_suggestion", "status"):
            setattr(clip, name, getattr(prepared, name))
        db.add(clip)

    logger.success(
        "文案完成 clip={} 状态={} 标题={!r}",
        clip_id,
        clip.status,
        clip.title,
    )
    if clip.status == ClipStatus.READY:
        export_manifest(clip_id)
    return clip


def _decide_status(
    auto_approve: bool,
    auto_approve_threshold: float,
    score: float,
    worth_publishing: bool,
) -> str:
    """根据 auto_* 开关决定切片状态。

    :param auto_approve: 是否启用自动批准。
    :param auto_approve_threshold: 自动批准分数阈值。
    :param score: 候选综合分。
    :param worth_publishing: 文案判断是否值得发布。
    :returns: :class:`~app.db.entities.ClipStatus` 之一。
    """
    if worth_publishing and auto_approve and score >= auto_approve_threshold:
        return ClipStatus.READY
    # 默认:等待人工审核。
    return ClipStatus.REVIEWING


def export_manifest(clip_id: int) -> str:
    """把成品切片的元数据导出为 ``ready_to_upload`` 下的 JSON 清单。

    清单引用成品 MP4 与封面路径,供阶段5 的上传模块消费(不复制大文件)。

    :param clip_id: ``final_clips`` 主键。
    :returns: 清单文件路径。
    :raises ValueError: 切片不存在时。
    """
    with get_session() as db:
        clip = db.get(FinalClip, clip_id)
        if clip is None:
            raise ValueError(f"切片不存在: id={clip_id}")
        candidate = db.get(HighlightCandidate, clip.candidate_id)
        session = db.get(RecordingSession, candidate.session_id) if candidate is not None else None
        session_id = session.id if session is not None else None
        from app.recording.metadata import SessionMetadata, read_metadata

        metadata = read_metadata(db, f"session_metadata:{session_id}", SessionMetadata) if session_id else None
        room = db.get(LiveRoom, session.room_id) if session is not None else None
        manifest = {
            "clip_id": clip.id,
            "candidate_id": clip.candidate_id,
            "session_id": session_id,
            "session_title": metadata.last_title if metadata is not None else None,
            "source_label": (
                room.uploader_name or room.title or f"场次 #{session_id}"
                if room
                else f"场次 #{session_id}"
                if session_id is not None
                else "未关联场次"
            ),
            "session_started_at": session.started_at.isoformat() if session is not None else None,
            "file_path": clip.file_path,
            "cover_path": clip.cover_path,
            "duration_s": clip.duration_s,
            "title": clip.title,
            "description": clip.description,
            "tags": json.loads(clip.tags_json) if clip.tags_json else [],
            "publish_suggestion": clip.publish_suggestion,
            "content_hash": clip.content_hash,
            "status": clip.status,
        }
    path = session_upload_dir(session_id) / f"clip_{clip_id}.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("已导出待上传清单: {}", path)
    return str(path)
