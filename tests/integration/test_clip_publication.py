from __future__ import annotations

import subprocess
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from app.core import settings_store
from app.db import job_store
from app.db.entities import ClipStatus, FinalClip, HighlightEvent, UploadStatus, UploadTask
from app.db.session import get_session
from app.publishing import journal, uploader
from tests.integration.test_batch_candidates import _candidate


def test_publish_returns_background_job_before_remote_upload_finishes(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.web.main import app

    started, release = Event(), Event()
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"controlled upload")
    with get_session() as db:
        db.add(FinalClip(id=18, candidate_id=1, file_path=str(media), title="标题", description="说明"))
    settings_store.set_bool("biliup_enabled", True)
    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')

    def external_upload(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        started.set()
        assert release.wait(10)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    with TestClient(app) as client:
        monkeypatch.setattr(uploader, "run_cancellable", external_upload)
        try:
            response = client.post("/api/clips/18/publish")
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "accepted" and body["job"]["type"] == "clip_upload"
            assert started.wait(5)
            assert client.post("/api/clips/18/reject").status_code == 409
        finally:
            release.set()
        deadline = monotonic() + 5
        while (job_data := job_store.get_job(body["job"]["id"]))["status"] == "running" and monotonic() < deadline:
            sleep(0.02)
        assert job_data["status"] == "succeeded"


def test_manual_publication_without_uploader_keeps_first_submission_id(temp_db: None, tmp_path: Path) -> None:
    from app.web.main import app

    settings_store.set_bool("biliup_enabled", False)
    media = tmp_path / "manual.mp4"
    media.write_bytes(b"local export")
    with get_session() as db:
        db.add(FinalClip(id=18, candidate_id=1, file_path=str(media), title="手动投稿", description="说明"))
    with TestClient(app) as client:
        assert client.post("/api/clips/18/publish").status_code == 200
        assert client.get("/api/uploads").json() == []
        for receipt in (" BV1234567890 ", "BV9876543210"):
            response = client.post("/api/clips/18/confirm-manual-upload", params={"submission_id": receipt})
            assert response.status_code == 200
        uploads = client.get("/api/uploads").json()
        assert len(uploads) == 1
        assert uploads[0]["clip_id"] == 18 and uploads[0]["remote_id"] == "BV1234567890"
        assert uploads[0]["uploader"] == "manual" and uploads[0]["status"] == UploadStatus.SUCCESS
        assert uploads[0]["attempts"] == uploads[0]["publish_generation"] == 0


def test_published_clip_cannot_be_queued_republished_or_rejected(temp_db: None) -> None:
    from app.web.main import app

    with get_session() as db:
        db.add(FinalClip(id=8, candidate_id=2, file_path="clip.mp4", status=ClipStatus.PUBLISHED))
    with TestClient(app) as client:
        for action in ("publish", "reject", "enqueue"):
            assert client.post(f"/api/clips/8/{action}").status_code == 409
    with get_session() as db:
        assert db.get(FinalClip, 8).status == ClipStatus.PUBLISHED


def test_candidate_rejection_keeps_pending_remote_result_available_for_confirmation(temp_db: None) -> None:
    from app.web.main import app

    with get_session() as db:
        db.add(_candidate(1))
        db.flush()
        db.add(HighlightEvent(candidate_id=1, session_id=1))
        db.add(FinalClip(id=8, candidate_id=1, file_path="clip.mp4", status=ClipStatus.READY))
        db.flush()
        db.add(UploadTask(clip_id=8, uploader="biliup", status=UploadStatus.RECONCILIATION_REQUIRED))
    with TestClient(app) as client:
        response = client.post("/api/candidates/1/reject")
        assert response.status_code == 409
        assert "投稿" in response.json()["detail"]
        assert client.post("/api/clips/8/publish").status_code == 409
        path = "/api/clips/8/confirm-manual-upload"
        assert client.post(path).status_code == 409
        assert client.post(path, params={"submission_id": "BV12345678901"}).status_code == 200
    with get_session() as db:
        assert db.get(FinalClip, 8).status == ClipStatus.PUBLISHED
