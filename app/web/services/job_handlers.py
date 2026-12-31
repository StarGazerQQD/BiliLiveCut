"""内置 Web 后台作业处理器。"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from app.core.sanitize import sanitize_diagnostic
from app.db.entities import UploadStatus

if TYPE_CHECKING:
    from app.jobs.context import JobContext
    from app.jobs.manager import JobManager


def register_job_handlers(manager: JobManager) -> None:
    """向作业管理器注册全部内置处理器。"""
    from app.publishing.job_recovery import recover_upload_job
    from app.recording.import_staging import recover_import
    from app.web.services._flash import publish_flash

    manager.register("candidate_render", _render_candidate)
    manager.register("flash_publish", publish_flash, recover=recover_upload_job)
    manager.register("review_rerender", _rerender_review)
    manager.register("collection_render", _render_collection)
    manager.register("singing_stream", _singing_stream)
    manager.register("chronicle_render", _chronicle)
    manager.register("clip_upload", _upload_clip, recover=recover_upload_job)
    manager.register("upload_retry", _retry_upload, recover=recover_upload_job)
    manager.register("local_import", _import_recording, recover=recover_import)
    manager.register("storage_rebuild", _rebuild_storage)
    manager.register("trend_collect", _collect_trends)
    manager.register("topic_cluster", _cluster_session_topics)
    manager.register("collection_copywriter", _generate_collection_copywriter)
    # 清理函数自行申请媒体独占锁，入口持有共享锁会令每次清理都跳过。
    manager.register("disk_maintenance", _run_disk_maintenance, track_media_usage=False)
    from app.analysis.editorial_reanalysis import run_editorial_reanalysis

    manager.register("editorial_reanalysis", run_editorial_reanalysis)


def _rebuild_storage(context: JobContext, payload: dict[str, Any]) -> dict[str, object]:
    from pathlib import Path

    from app.core.config import settings
    from app.recording.library_rebuild import LibraryRebuild, rebuild_library

    parent = Path(settings.storage_root).resolve() / "rebuilds"
    if parent.resolve() != parent:
        raise ValueError("重建输出目录不能重定向")
    parent.mkdir(exist_ok=True)
    context.report(5, "正在读取历史来源并核对场次关联")
    output = parent / f"{context.job_id}-{context.attempt}"
    return rebuild_library(
        LibraryRebuild.model_validate(payload), output, check_cancelled=context.check_cancelled
    ).model_dump(mode="json")


def _import_recording(context: JobContext, payload: dict[str, Any]) -> dict[str, object]:
    from app.recording.imports import prepare_import

    return prepare_import(context, str(payload["import_id"]))


def _render_candidate(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.web.services.candidates import approve_candidate_sync

    candidate_id = int(payload["candidate_id"])
    context.report(5, "正在批准候选")
    clip_id = approve_candidate_sync(
        candidate_id,
        reviewed_by=str(payload["reviewed_by"]),
        **{k: payload[k] for k in ("reason", "goal") if k in payload},
        progress_callback=context.report,
        cancel_check=context.cancelled,
        job_context=context,
    )
    if clip_id is None:
        raise RuntimeError("候选出片失败")
    return {"candidate_id": candidate_id, "clip_id": clip_id}


def _rerender_review(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.pipeline.orchestrator import produce_clip

    candidate_id = int(payload["candidate_id"])
    context.report(5, "正在准备审核版本")
    clip = produce_clip(
        candidate_id,
        auto_upload=False,
        start_ts=datetime.fromisoformat(str(payload["start_ts"])),
        end_ts=datetime.fromisoformat(str(payload["end_ts"])),
        output_suffix=f"job_{context.job_id}_{context.attempt}_{payload['version']}",
        progress_callback=context.report,
        cancel_check=context.cancelled,
        render_variants=False,
        job_context=context,
        result_metadata={"version": payload["version"]},
    )
    if clip is None:
        raise RuntimeError("审核版本渲染失败")
    return {
        "candidate_id": candidate_id,
        "clip_id": clip.id,
        "file_path": clip.file_path,
        "version": payload["version"],
    }


def _chronicle(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.pipeline._chronicle import render_chronicle

    return render_chronicle(context, payload)


def _singing_stream(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.pipeline._singing import run_singing_export

    return run_singing_export(context, payload)


def _render_collection(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.pipeline.collection import render_collection

    context.report(5, "正在准备合集素材")
    result = render_collection(
        int(payload["topic_id"]),
        [int(value) for value in payload["event_ids"]],
        payload["chapter_titles"],
        bool(payload["include_chapter_cards"]),
        expected_session_id=payload.get("session_id"),
        progress_callback=context.report,
        cancel_check=context.cancelled,
        job_context=context,
    )
    if result is None:
        raise RuntimeError("合集渲染失败，需至少两个可用成片")
    return {"variant_id": result.id, "file_path": result.file_path, "duration_s": result.duration_s}


def _upload_clip(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.publishing.uploader import enqueue_and_upload

    context.report(10, "正在执行上传预检")
    context.check_cancelled()
    task = enqueue_and_upload(int(payload["clip_id"]), job_attempt=context.token, new_submission=True)
    context.check_cancelled()
    if task.status not in {UploadStatus.SUCCESS, UploadStatus.MANUAL_EXPORT_READY}:
        raise RuntimeError(
            f"上传未完成 upload_task_id={task.id} status={task.status}: "
            f"{sanitize_diagnostic(task.last_error or '请核对平台结果')}"
        )
    return {"task_id": task.id, "status": task.status, "error": None}


def _retry_upload(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.publishing.uploader import process_upload_task

    context.report(10, "正在重新执行上传")
    context.check_cancelled()
    task = process_upload_task(int(payload["upload_task_id"]), job_attempt=context.token, explicit_retry=True)
    context.check_cancelled()
    if task.status not in {UploadStatus.SUCCESS, UploadStatus.MANUAL_EXPORT_READY}:
        raise RuntimeError(
            f"上传未完成 upload_task_id={task.id} status={task.status}: "
            f"{sanitize_diagnostic(task.last_error or '请核对平台结果')}"
        )
    return {"task_id": task.id, "status": task.status, "error": None}


def _collect_trends(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.web.services.trends import collect_trends_sync

    topic = str(payload.get("topic") or "").strip()
    context.report(10, "正在联网采集网感热点资料")
    context.check_cancelled()
    result = collect_trends_sync(topic=topic)
    context.check_cancelled()
    if result["enabled"] is False:
        raise RuntimeError("网感资料库未启用，请在设置中启用后再采集")
    context.report(100, "网感资料采集完成")
    return result


def _cluster_session_topics(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.analysis.topic_cluster import cluster_candidates
    from app.web.services.source_identity import attach_session_sources

    session_id = int(payload["session_id"])
    context.report(10, f"正在对场次 #{session_id} 候选进行主题聚类")
    context.check_cancelled()
    topics = cluster_candidates(session_id)
    attach_session_sources(topics)
    context.check_cancelled()
    context.report(100, f"场次 #{session_id} 主题聚类完成")
    return {"status": "clustered", "session_id": session_id, "topic_count": len(topics)}


def _generate_collection_copywriter(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.publishing.collection_copywriter import generate_copywriter_for_topic

    topic_id = int(payload["topic_id"])
    context.report(10, f"正在为主题 #{topic_id} 生成合集文案")
    context.check_cancelled()
    if "event_ids" in payload:
        result = generate_copywriter_for_topic(
            topic_id,
            event_ids=payload["event_ids"],
            chapter_titles=payload["chapter_titles"],
            include_chapter_cards=payload["include_chapter_cards"],
        )
    else:
        result = generate_copywriter_for_topic(topic_id)
    context.check_cancelled()
    if result is None:
        raise RuntimeError("文案生成失败")
    context.report(100, "合集文案生成完成")
    return dict(result)


def _run_disk_maintenance(context: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.pipeline.storage_lifecycle import run_disk_maintenance

    _ = payload
    context.report(10, "正在扫描并清理过期录制与临时文件")
    context.check_cancelled()
    result = run_disk_maintenance(maintenance=context)
    context.check_cancelled()
    context.report(100, "磁盘空间维护完成")
    return dict(result)
