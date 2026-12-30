"""同主题高光合集编辑与渲染P2)。

流程:
1. 从 Topic 中选取已批准事件,按叙事顺序排列;
2. 检测相邻片段重叠上下文,自动裁掉重复区域;
3. 将时间接近且内容连续的片段合并;
4. 统一响度、字幕样式;
5. 片段间插入可选章节标题卡;
6. 渲染输出单一横屏 MP4。

不引入复杂转场,仅做硬切或简短淡入淡出。
"""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from loguru import logger
from sqlmodel import select

from app.clipping.core import _card_text, _escape_filter_value, _font_option, probe_concat_media
from app.clipping.drafts import (
    input_fingerprint,
    is_collection_clip,
    register_variant,
    staged_export,
    version_fingerprint,
)
from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.metrics import record_render_time
from app.core.paths import resolve_storage_path, session_clips_dir, to_storage_relative
from app.core.process_control import ProcessCancelledError, run_cancellable
from app.core.resource_governor import current_budget, ffmpeg_filter_args, ffmpeg_thread_args
from app.core.sanitize import safe_exception_summary
from app.db.candidate_origin import is_chronicle_key, is_chronicle_topic_link
from app.db.entities import (
    CandidateStatus,
    ClipStatus,
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    HighlightTopic,
    RenderStatus,
    Topic,
)
from app.db.session import get_session

if TYPE_CHECKING:
    from sqlmodel import Session

    from app.jobs.context import JobContext


CHAPTER_CARD_SECONDS = 2


def chapter_cards(titles: list[str] | None, count: int, enabled: bool) -> list[str] | None:
    """返回逐章卡片文字。全部留空时使用素材默认标题，部分留空时跳过相应卡片。"""
    if not enabled:
        return [""] * count
    selected = [title.strip() for title in (titles or [])[:count]]
    if not any(selected):
        return None
    return selected + [""] * (count - len(selected))


def collection_source_clip(db: Session, candidate: HighlightCandidate) -> FinalClip | None:
    """选取最新的可用单片，避免把上次的合集作为本次的输入。"""
    if is_chronicle_key(candidate.dedup_hash):
        return None
    if candidate.status in {CandidateStatus.REJECTED, CandidateStatus.CLEANED}:
        return None
    return db.exec(
        select(FinalClip)
        .where(
            FinalClip.candidate_id == candidate.id,
            FinalClip.status.in_([ClipStatus.GENERATED, ClipStatus.REVIEWING, ClipStatus.READY, ClipStatus.PUBLISHED]),
            ~is_collection_clip(),
        )
        .order_by(FinalClip.created_at.desc(), FinalClip.id.desc())
        .limit(1)
    ).first()


def get_collection_events(topic_id: int) -> list[dict[str, object]]:
    """获取主题下所有关联事件(含排序和时长)。

    :param topic_id: 主题 id。
    :returns: 事件列表(按 sort_order 排序)。
    """
    with get_session() as db:
        if db.get(Topic, topic_id) is None:
            return []
        links = db.exec(
            select(HighlightTopic)
            .where(
                HighlightTopic.topic_id == topic_id,
                ~is_chronicle_topic_link(),
            )
            .order_by(HighlightTopic.sort_order.asc(), HighlightTopic.created_at.asc())
        ).all()
        events = []
        for link in links:
            event = db.get(HighlightEvent, link.event_id)
            cand = db.get(HighlightCandidate, event.candidate_id) if event else None
            if cand is None:
                continue
            c = collection_source_clip(db, cand)
            clip_info = None
            if c is not None:
                clip_info = {
                    "id": c.id,
                    "file_path": c.file_path,
                    "duration_s": c.duration_s,
                    "title": c.title,
                }
            start = event.adjusted_start_ts or cand.start_ts
            end = event.adjusted_end_ts or cand.end_ts
            dur = (end - start).total_seconds() if start and end else 0
            events.append(
                {
                    "event_id": event.id,
                    "candidate_id": cand.id,
                    "score": cand.highlight_score,
                    "reason": cand.reason,
                    "start_ts": start.isoformat() if start else None,
                    "end_ts": end.isoformat() if end else None,
                    "duration_s": round(dur, 1),
                    "clip": clip_info,
                    "sort_order": link.sort_order,
                    "chapter_title": link.chapter_title,
                }
            )
        # 按 sort_order 排序。
        events.sort(key=lambda e: e["sort_order"])
        return events


def detect_overlap(events: Sequence[dict], threshold_s: float = 2.0) -> list[dict]:
    """检测相邻事件是否存在上下文重叠(同一原始片段且时间接近)。

    :param events: 按顺序排列的事件列表。
    :param threshold_s: 重叠阈值(秒),低于此值视为可合并。
    :returns: 重叠信息 ``[{index, overlap_s, mergeable}]``。
    """
    overlaps = []
    for i in range(len(events) - 1):
        a_end = events[i].get("end_ts")
        b_start = events[i + 1].get("start_ts")
        if not a_end or not b_start:
            overlaps.append({"index": i, "overlap_s": 0, "mergeable": False})
            continue
        a_end_dt = datetime.fromisoformat(a_end)
        b_start_dt = datetime.fromisoformat(b_start)
        diff_s = (b_start_dt - a_end_dt).total_seconds()
        if diff_s < 0:
            # 有重叠。
            overlaps.append({"index": i, "overlap_s": abs(diff_s), "mergeable": True})
        elif diff_s <= threshold_s:
            # 时间接近,可合并。
            overlaps.append({"index": i, "overlap_s": 0, "gap_s": diff_s, "mergeable": True})
        else:
            overlaps.append({"index": i, "overlap_s": 0, "gap_s": diff_s, "mergeable": False})
    return overlaps


@media_reference_scope()
def render_collection(
    topic_id: int,
    event_ids: list[int],
    chapter_titles: list[str] | None = None,
    include_chapter_cards: bool = True,
    *,
    expected_session_id: int | None = None,
    progress_callback: Callable[[int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    job_context: JobContext | None = None,
) -> ClipVariant | None:
    """在独占输出范围内计算并发布合集，失败或取消时清理未引用文件。"""
    with get_session() as db:
        topic = db.get(Topic, topic_id)
        if topic is None:
            raise ValueError(f"主题不存在: id={topic_id}")
        if expected_session_id is not None and topic.session_id != expected_session_id:
            raise ValueError("合集所属场次与入队时不一致")
        output = session_clips_dir(topic.session_id) / f"collection_{topic_id}_{uuid4().hex}.mp4"
    if output.exists():
        raise FileExistsError("当前合集输出已存在，拒绝覆盖")
    prefix = f".collection-{job_context.token.export_id}-" if job_context is not None else ".collection-"
    with staged_export(output, prefix) as (staged, publish):
        return _render_collection(
            topic_id,
            event_ids,
            chapter_titles,
            include_chapter_cards,
            output=output,
            out_file=staged,
            publish=publish,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            job_context=job_context,
        )


def _render_collection(
    topic_id: int,
    event_ids: list[int],
    chapter_titles: list[str] | None,
    include_chapter_cards: bool,
    *,
    output: Path,
    out_file: Path,
    publish: Callable[[], None],
    progress_callback: Callable[[int, str], None] | None,
    cancel_check: Callable[[], bool] | None,
    job_context: JobContext | None,
) -> ClipVariant | None:
    """将同主题的多个高光拼接为合集 MP4。

    流程:
    1. 收集每个事件的 FinalClip 文件路径。
    2. 对每个 clip 做响度标准化(EBU R128)。
    3. 生成章节标题卡(可选,纯色背景+白色文字,2秒)。
    4. 用 FFmpeg concat 滤镜拼接。
    5. 在同一事务中登记合集版本和待审核成片，保留每个来源单片的状态。

    :param topic_id: 主题 id。
    :param event_ids: 按顺序排列的事件 id 列表。
    :param chapter_titles: 章节标题列表(与 event_ids 一一对应)。
    :param include_chapter_cards: 是否插入章节标题卡。
    :param progress_callback: 可选的进度回调。
    :param cancel_check: 可选的取消检查。
    :returns: 新 ClipVariant 对象或 ``None``。
    """
    if len(event_ids) < 2 or len(set(event_ids)) != len(event_ids):
        logger.warning("合集至少需要 2 个事件,只有 {} 个。", len(event_ids))
        return None
    _collection_progress(progress_callback, 8, "正在检查合集素材")
    _check_collection_cancel(cancel_check)

    with get_session() as db:
        topic = db.get(Topic, topic_id)
        if topic is None:
            logger.error("主题 {} 不存在。", topic_id)
            return None
        topic_snapshot = topic.model_dump(mode="json")
        if output.parent != session_clips_dir(topic.session_id):
            raise ValueError("主题所属场次已变化，拒绝写入其他场次目录")
        input_snapshots: dict[int, str] = {}
        clip_snapshots: dict[int, dict[str, object]] = {}

        # 收集 clip 文件。
        links = {
            link.event_id: link for link in db.exec(select(HighlightTopic).where(HighlightTopic.topic_id == topic_id))
        }
        if not set(event_ids).issubset(links):
            logger.error("合集请求包含不属于主题 {} 的事件", topic_id)
            return None
        clip_files = []
        cards = chapter_cards(chapter_titles, len(event_ids), include_chapter_cards)
        use_defaults = cards is None
        titles = [] if cards is None else cards
        saved_titles = {eid: links[eid].chapter_title for eid in event_ids} if use_defaults else {}
        for eid in event_ids:
            event = db.get(HighlightEvent, eid)
            cand = db.get(HighlightCandidate, event.candidate_id) if event else None
            if cand is None:
                logger.warning("事件 {} 找不到候选。", eid)
                return None
            if event.session_id != topic.session_id or cand.session_id != topic.session_id:
                raise ValueError("合集事件与候选必须属于主题的同一场次")
            clips = collection_source_clip(db, cand)
            if clips is None or not clips.file_path or not resolve_storage_path(clips.file_path).exists():
                logger.warning("事件 {} 没有可用成品文件。", eid)
                return None
            assert clips.id is not None and cand.id is not None
            if use_defaults:
                titles.append(
                    (saved_titles[eid] or "").strip()
                    or (clips.title or "").strip()
                    or (cand.reason or "").strip()
                    or f"事件 #{eid}"
                )
            input_snapshots[cand.id] = input_fingerprint(db, cand.id)
            clip_snapshots[clips.id] = clips.model_dump(mode="json")
            clip_files.append(
                {
                    "path": str(resolve_storage_path(clips.file_path)),
                    "candidate_id": cand.id,
                    "duration": clips.duration_s or 0,
                }
            )

    if len(clip_files) < 2:
        logger.error("可用成品文件不足 2 个,无法生成合集。")
        return None

    started = time.monotonic()
    normalized_paths: list[str] = []
    with tempfile.TemporaryDirectory(prefix="blc_collection_") as tmp:
        tmp_path = Path(tmp)

        # 1) 响度标准化每个 clip。
        for i, cf in enumerate(clip_files):
            _check_collection_cancel(cancel_check)
            _collection_progress(
                progress_callback,
                15 + int((i / max(len(clip_files), 1)) * 40),
                f"正在标准化第 {i + 1}/{len(clip_files)} 个片段",
            )
            norm_path = tmp_path / f"norm_{i:03d}.mp4"
            try:
                run_cancellable(
                    [
                        settings.ffmpeg_path,
                        "-y",
                        "-v",
                        "error",
                        *ffmpeg_thread_args(),
                        "-i",
                        cf["path"],
                        *ffmpeg_thread_args(),
                        "-af",
                        "loudnorm=I=-16:TP=-1.5:LRA=11:linear=true",
                        "-c:v",
                        "copy",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        str(norm_path),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=120,
                    cancel_check=cancel_check,
                )
                normalized_paths.append(str(norm_path))
            except ProcessCancelledError:
                raise
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("响度标准化失败 clip={},使用原始文件: {}", cf["path"], safe_exception_summary(exc))
                normalized_paths.append(cf["path"])

        # 2) 章节直接参与音视频拼接，不生成持久的中间视频。
        _collection_progress(progress_callback, 60, "正在拼接合集")
        _check_collection_cancel(cancel_check)
        try:
            inputs, starts = _collection_inputs(normalized_paths, titles, tmp_path, cancel_check)
            run_cancellable(
                [
                    settings.ffmpeg_path,
                    "-y",
                    "-v",
                    "warning",
                    *inputs,
                    "-c:v",
                    "libx264",
                    "-crf",
                    "23",
                    "-preset",
                    "medium",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(out_file),
                ],
                check=True,
                capture_output=True,
                timeout=300,
                cancel_check=cancel_check,
            )
        except ProcessCancelledError:
            out_file.unlink(missing_ok=True)
            raise
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.error("合集渲染失败: {}", safe_exception_summary(exc))
            return None

    if not out_file.exists():
        return None
    _collection_progress(progress_callback, 90, "正在保存合集信息")
    try:
        _check_collection_cancel(cancel_check)
    except ProcessCancelledError:
        out_file.unlink(missing_ok=True)
        raise

    # 计算文件哈希。
    digest = hashlib.sha256()
    with out_file.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            _check_collection_cancel(cancel_check)
            digest.update(block)
    file_hash = digest.hexdigest()[:16]
    # 使用实际成片的时长和分辨率。
    try:
        duration_s, width, height, _ = probe_concat_media(str(out_file), cancel_check)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.error("合集时长探测失败 file={}: {}", out_file, safe_exception_summary(exc))
        out_file.unlink(missing_ok=True)
        return None

    record_render_time((time.monotonic() - started) * 1000)
    # 正式结果、输入条件与作业终态在同一写事务内复验和提交。
    transaction = job_context.result_transaction() if job_context is not None else get_session()
    with transaction as db:
        if job_context is None:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        _check_collection_cancel(cancel_check)
        topic = db.get(Topic, topic_id)
        if topic is None or topic.model_dump(mode="json") != topic_snapshot:
            raise ValueError("主题已改变，拒绝发布旧输入生成的合集")
        current_titles = dict(
            db.exec(
                select(HighlightTopic.event_id, HighlightTopic.chapter_title).where(HighlightTopic.topic_id == topic_id)
            ).all()
        )
        if not set(event_ids).issubset(current_titles):
            raise ValueError("合集事件关联已改变，拒绝发布")
        if any(current_titles[eid] != title for eid, title in saved_titles.items()):
            raise ValueError("章节标题已改变，拒绝发布旧输入生成的合集")
        for candidate_id, fingerprint in input_snapshots.items():
            if input_fingerprint(db, candidate_id) != fingerprint:
                raise ValueError("合集候选或审核内容已改变，拒绝发布")
        for clip_id, snapshot in clip_snapshots.items():
            source_clip = db.get(FinalClip, clip_id)
            if source_clip is None or source_clip.model_dump(mode="json") != snapshot:
                raise ValueError("合集来源成片已改变，拒绝发布")
        variant = ClipVariant(
            event_id=event_ids[0],
            variant_type=ClipVariantType.COLLECTION_CHAPTER,
            has_subtitles=True,
            resolution=f"{width}x{height}",
            file_path=to_storage_relative(output),
            file_hash=file_hash,
            duration_s=round(duration_s, 2),
            render_status=RenderStatus.DONE,
            version_number=1,
        )
        variant.render_config_hash = version_fingerprint(
            variant,
            {
                "topic": topic_id,
                "events": event_ids,
                "sources": list(input_snapshots.values()),
                "clips": list(clip_snapshots),
                "cards": include_chapter_cards,
                "titles": titles,
                "content": digest.hexdigest(),
            },
        )
        variant = register_variant(db, variant)
        db.flush()
        db.refresh(variant)

        # 标记主题为已生成合集。
        topic.is_collection = True
        db.add(topic)

        # 与合集版本使用同一首章追溯场次，投稿和审核仍以独立成片编号为准。
        collection = FinalClip(
            candidate_id=clip_files[0]["candidate_id"],
            file_path=variant.file_path,
            title=topic.title or f"主题合集 #{topic_id}",
            description=topic.summary,
            content_hash=file_hash,
            duration_s=variant.duration_s,
            width=width,
            height=height,
            status=ClipStatus.REVIEWING,
        )
        db.add(collection)
        db.flush()

        if job_context is not None:
            job_context.complete(
                db,
                {
                    "variant_id": variant.id,
                    "clip_id": collection.id,
                    "chapters": [
                        {"event_id": event_id, "start_s": round(start, 3)}
                        for event_id, start in zip(event_ids, starts, strict=True)
                    ],
                    "file_path": variant.file_path,
                    "duration_s": variant.duration_s,
                },
            )

        _check_collection_cancel(cancel_check)
        publish()

    logger.info("合集渲染完成: {} ({} 个片段,{:.1f}s)", output, len(normalized_paths), duration_s)
    return variant


def _collection_progress(
    callback: Callable[[int, str], None] | None,
    progress: int,
    message: str,
) -> None:
    """报告合集渲染进度。"""
    if callback is not None:
        callback(progress, message)


def _check_collection_cancel(cancel_check: Callable[[], bool] | None) -> None:
    """在合集阶段边界响应取消。"""
    if cancel_check is not None and cancel_check():
        raise ProcessCancelledError("用户取消了合集渲染")


def _collection_inputs(
    paths: list[str], titles: list[str], directory: Path, cancel_check: Callable[[], bool] | None
) -> tuple[list[str], list[float]]:
    """统一画幅和采样率，按实测输入和实际插入的标题卡记录各章起点。"""
    font = None
    budget = current_budget()
    command = ffmpeg_filter_args(budget)
    filters: list[str] = []
    pairs: list[str] = []
    starts: list[float] = []
    elapsed = 0.0
    width = height = 0
    for i, path in enumerate(paths):
        _check_collection_cancel(cancel_check)
        duration, source_width, source_height, audio = probe_concat_media(path, cancel_check)
        if i == 0:
            width, height = source_width, source_height
        command.extend([*ffmpeg_thread_args(budget, streams=len(paths)), "-i", path])
        starts.append(elapsed)
        elapsed += duration
        if i < len(titles) and (title := _card_text(titles[i])):
            font = font or _font_option("Noto Sans SC")
            elapsed += CHAPTER_CARD_SECONDS
            text = directory / f"chapter_{i}.txt"
            text.write_text(title, encoding="utf-8")
            filters.append(
                f"color=c=0x1a1a2e:s={width}x{height}:d={CHAPTER_CARD_SECONDS}:r=30,"
                f"drawtext=expansion=none:textfile={_escape_filter_value(text.as_posix())}:{font}:"
                f"fontcolor=white:fontsize={max(12, height // 22)}:x=(w-text_w)/2:y=(h-text_h)/2:"
                f"box=1:boxcolor=black@0.3:boxborderw=20[card{i}]"
            )
            filters.append(f"anullsrc=r=48000:cl=stereo:d={CHAPTER_CARD_SECONDS}[silence{i}]")
            pairs.append(f"[card{i}][silence{i}]")
        filters.append(
            f"[{i}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=PTS-STARTPTS[v{i}]"
        )
        filters.append(
            f"[{i}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{i}]"
            if audio
            else f"anullsrc=r=48000:cl=stereo:d={duration:.6f}[a{i}]"
        )
        pairs.append(f"[v{i}][a{i}]")
    filters.append(f"{''.join(pairs)}concat=n={len(pairs)}:v=1:a=1[v][a]")
    command.extend(["-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]", "-fps_mode", "vfr"])
    return [*command, *ffmpeg_thread_args(budget)], starts
