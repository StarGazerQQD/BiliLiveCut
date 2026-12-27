from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.core import settings_store
from app.db.entities import ClipStatus, FinalClip, LiveRoom, SegmentTask, TaskStatus, UploadTask
from app.db.session import get_session
from app.plugins import manager
from app.publishing import scheduler
from app.publishing.uploader import process_upload_task
from tests.approval_fixtures import seed_automatic_task
from tests.integration.test_review_workflow import review_client as review_client

if TYPE_CHECKING:
    from pytest import MonkeyPatch

ADMIN = ("admin", "admin-pass")
PATH = "/api/uploads/schedule"


def _clip(media: Path, monkeypatch: MonkeyPatch) -> int:
    tid = seed_automatic_task(media, monkeypatch, stage=TaskStatus.AWAITING_PUBLISH_CONFIRMATION)
    settings_store.set_bool("auto_upload", True)
    settings_store.set_bool("biliup_enabled", True)
    with get_session() as db:
        task = db.get(SegmentTask, tid)
        assert task
        clip = FinalClip(
            candidate_id=task.candidate_id,
            file_path=str(media),
            title="成片",
            description="说明",
            status=ClipStatus.READY,
        )
        db.add(clip)
        db.flush()
        assert clip.id
        task.clip_id = clip.id
        return clip.id


def test_admin_schedule_cannot_send_early_or_after_cancel_or_revocation(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    cid = _clip(pcm_wav, monkeypatch)
    now = datetime.now(UTC)
    body = {"clips": [cid], "targets": ["biliup"], "times": [(now + timedelta(hours=1)).isoformat()], "confirm": True}
    assert review_client.post(PATH, auth=("alice", "alice-pass"), json=body).status_code == 403
    assert review_client.post(PATH, auth=ADMIN, json=body | {"times": ["2031-05-02T11:00"]}).status_code == 422
    created = review_client.post(PATH, auth=ADMIN, json=body)
    assert created.status_code == 200, created.text
    tid = created.json()[0]
    assert scheduler.next_due() is None
    assert review_client.post(PATH, auth=ADMIN, json=body).status_code == 409
    assert process_upload_task(tid, explicit_retry=True).status == "scheduled"
    assert review_client.post(f"/api/uploads/{tid}/retry", auth=ADMIN).status_code == 409
    assert review_client.post(f"{PATH}/{tid}/cancel", auth=ADMIN).status_code == 200
    assert review_client.post(PATH, auth=ADMIN, json=body).status_code == 200
    with get_session() as db:
        room = db.exec(select(LiveRoom)).one()
        room.authorized = False
    monkeypatch.setattr(scheduler, "utcnow", lambda: now + timedelta(hours=1, seconds=10))
    assert scheduler.next_due() == tid
    scheduler.dispatch_due(tid)
    with get_session() as db:
        task = db.get(UploadTask, tid)
        assert task and task.attempts == 0 and task.status == "failed_permanent"


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [True, False])
async def test_two_enabled_upload_plugins_get_independent_receipts(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, unknown: bool
) -> None:
    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    root = tmp_path / "plugins"
    host = manager.PluginManager(root)
    monkeypatch.setattr(manager, "plugin_manager", host)
    for name in ("douyin", "youtube_shorts"):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "plugin.json").write_text(
            json.dumps(
                {
                    "id": name,
                    "name": name,
                    "version": "1",
                    "api_version": "1",
                    "entrypoint": "main.py:Plugin",
                    "capabilities": ["uploader"],
                }
            ),
            encoding="utf-8",
        )
        (folder / "main.py").write_text(
            f"""from app.plugins import BasePlugin
from app.publishing.uploader import Uploader, UploadResult
class Plugin(BasePlugin, Uploader):
    name = '{name}'
    def upload(self, clip):
        if {unknown} and self.name=="youtube_shorts":
            return UploadResult(False,'remote_result_unknown',request_may_have_been_sent=True)
        return UploadResult(True, 'success', self.name + str(clip['id']))
""",
            encoding="utf-8",
        )
    await host.start()
    try:
        for name in ("douyin", "youtube_shorts"):
            await host.set_enabled(name, True)
        due = datetime.now(UTC) + timedelta(hours=1)
        request = scheduler.PublishPlan(clips=[cid], targets=["douyin", "youtube_shorts"], times=[due], confirm=True)
        ids = await asyncio.to_thread(scheduler.schedule, request, "admin")
        monkeypatch.setattr(scheduler, "utcnow", lambda: due + timedelta(seconds=1))
        for tid in ids:
            assert scheduler.next_due() == tid
            await asyncio.to_thread(scheduler.dispatch_due, tid)
            await asyncio.to_thread(scheduler.dispatch_due, tid)
        assert scheduler.next_due() is None
        with get_session() as db:
            tasks = db.exec(select(UploadTask).order_by(UploadTask.id)).all()
            assert [(t.status, t.attempts, t.remote_id) for t in tasks] == [
                ("success", 1, "douyin" + str(cid)),
                ("reconciliation_required", 1, None) if unknown else ("success", 1, "youtube_shorts" + str(cid)),
            ]
        if unknown:
            from app.web.services.publishing import confirm_not_received

            await asyncio.to_thread(confirm_not_received, ids[1], cid, 1, "admin")
            with get_session() as db:
                statuses = db.exec(select(UploadTask.status).order_by(UploadTask.id)).all()
                assert list(statuses) == ["success", "failed_permanent"]
    finally:
        await host.stop()
