"""阶段5:上传预检、查重、频控、manual 上传与设置开关测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path


def _make_clip(tmp_path: Path, title: str = "标题", desc: str = "简介", chash: str = "h1") -> int:
    """插入一个带真实文件的成品切片,返回其 id。"""
    from app.db.entities import FinalClip
    from app.db.session import get_session

    f = tmp_path / f"{chash}.mp4"
    f.write_bytes(b"\x00" * 1024)
    with get_session() as db:
        clip = FinalClip(
            candidate_id=1,
            file_path=str(f),
            title=title,
            description=desc,
            content_hash=chash,
            tags_json='["a","b"]',
            duration_s=10.0,
        )
        db.add(clip)
        db.flush()
        return clip.id


def test_precheck_ok(temp_db: None, tmp_path: Path) -> None:
    """完整的切片通过全部预检。"""
    from app.publishing.uploader import precheck_clip

    cid = _make_clip(tmp_path)
    result = precheck_clip(cid)
    assert result.ok, result.reasons


def test_precheck_missing_title_and_file(temp_db: None, tmp_path: Path) -> None:
    """缺标题与缺文件都会被预检拦截。"""
    from app.db.entities import FinalClip
    from app.db.session import get_session
    from app.publishing.uploader import precheck_clip

    with get_session() as db:
        clip = FinalClip(
            candidate_id=1,
            file_path=str(tmp_path / "nope.mp4"),
            title="",
            description="",
        )
        db.add(clip)
        db.flush()
        cid = clip.id
    result = precheck_clip(cid)
    assert not result.ok
    assert any("标题" in r for r in result.reasons)
    assert any("文件" in r for r in result.reasons)


def test_precheck_frequency_limit(temp_db: None, tmp_path: Path) -> None:
    """超过每小时投稿上限会被频控拦截。"""
    from app.core.config import settings
    from app.db.entities import UploadStatus, UploadTask
    from app.db.session import get_session
    from app.publishing.uploader import precheck_clip

    cid = _make_clip(tmp_path)
    with get_session() as db:
        for i in range(settings.upload_max_per_hour):
            db.add(
                UploadTask(
                    clip_id=cid,
                    status=UploadStatus.SUCCESS,
                    updated_at=datetime.now(UTC),
                    uploader=f"test_{i}",  # V0.1.12.7: UNIQUE(clip_id,uploader) 要求不同 uploader
                )
            )
    result = precheck_clip(cid)
    assert not result.ok
    assert any("频率" in r for r in result.reasons)


def test_manual_export_does_not_consume_upload_quota_or_block_same_content(temp_db: None, tmp_path: Path) -> None:
    from app.core.paths import ready_to_upload_dir
    from app.db.entities import ClipStatus, FinalClip, UploadStatus, UploadTask
    from app.db.session import get_session
    from app.publishing.uploader import _recent_success_count, enqueue_and_upload, precheck_clip, process_upload_task
    from app.web.services.publishing import list_uploads

    cid = _make_clip(tmp_path)
    task = enqueue_and_upload(cid)
    assert task.status == UploadStatus.MANUAL_EXPORT_READY
    assert task.remote_id is None and task.claimed_by is None
    assert task.uploader == "manual"
    assert (ready_to_upload_dir() / "unassigned" / f"clip_{cid}.json").exists()
    # V0.1.12.7: ManualUploader 不再标记 FinalClip 为 PUBLISHED
    with get_session() as db:
        clip = db.get(FinalClip, cid)
        assert clip.status != ClipStatus.PUBLISHED, "ManualUploader 不应自动标记 PUBLISHED"
    other = _make_clip(tmp_path)
    assert _recent_success_count(1) == 0 and precheck_clip(other).ok
    with get_session() as db:
        legacy = db.get_one(UploadTask, task.id)
        legacy.status = UploadStatus.SUCCESS
        legacy.remote_id = "manual"
    assert _recent_success_count(1) == 0 and precheck_clip(other).ok
    assert list_uploads()[0]["status"] == UploadStatus.MANUAL_EXPORT_READY
    assert list_uploads()[0]["remote_id"] is None
    assert enqueue_and_upload(cid).status == UploadStatus.MANUAL_EXPORT_READY
    assert process_upload_task(task.id).status == UploadStatus.MANUAL_EXPORT_READY
    with get_session() as db:
        assert db.get_one(UploadTask, task.id).remote_id == "manual"
        db.get_one(FinalClip, cid).status = ClipStatus.PUBLISHED
    assert _recent_success_count(1) == 1
    assert any("查重" in reason for reason in precheck_clip(other).reasons)
    with get_session() as db:
        db.add(UploadTask(clip_id=cid, uploader="biliup", status=UploadStatus.SUCCESS, remote_id="BV12345678901"))
    assert _recent_success_count(1) == 1


def test_manual_confirmation_persists_receipt_and_generation(temp_db: None, tmp_path: Path) -> None:
    from contextlib import closing

    from fastapi.testclient import TestClient

    from app.db.entities import UploadTask
    from app.db.session import get_session
    from app.publishing.uploader import enqueue_and_upload
    from app.web.main import app

    cid = _make_clip(tmp_path)
    task = enqueue_and_upload(cid)
    assert task.remote_id is None
    with get_session() as db:
        db.get_one(UploadTask, task.id).publish_generation = 2
    with closing(TestClient(app)) as http:
        for receipt in ("BV12345678901", "BV12345678902"):
            response = http.post(f"/api/clips/{cid}/confirm-manual-upload", params={"submission_id": receipt})
            assert response.status_code == 200
            item = http.get("/api/uploads").json()[0]
            assert item["status"] == "success"
            assert item["remote_id"] == "BV12345678901"
            assert item["publish_generation"] == 2 and item["created_at"] and item["updated_at"]


def test_settings_store_toggle(temp_db: None) -> None:
    """运行时开关默认关闭,设置后生效。"""
    from app.core import settings_store

    assert settings_store.biliup_enabled() is False
    assert settings_store.upload_active() is False
    settings_store.set_bool("biliup_enabled", True)
    assert settings_store.biliup_enabled() is True
    assert settings_store.upload_active() is True
