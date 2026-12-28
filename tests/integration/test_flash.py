from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlmodel import select

from app.core import settings_store
from app.core.config import Settings, settings
from app.db import job_store
from app.db.entities import (
    AppSetting,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RawSegment,
    RecordingSession,
    SegmentTask,
    UploadTask,
)
from app.db.session import get_session
from app.notify import _flash, delivery
from app.pipeline.workers.analyze import _get_or_create_candidate, _get_or_create_event
from app.publishing import uploader
from app.web.services._flash import check_request, offer
from app.web.services.background_jobs import WebJobManager

if TYPE_CHECKING:
    from pytest import MonkeyPatch


@pytest.fixture
def flash(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "notify_enabled", True)
    monkeypatch.setattr(settings, "notify_flash_enabled", True)
    monkeypatch.setattr(settings, "notify_flash_origin", "https://review.example.org")
    monkeypatch.setattr(settings, "notify_flash_telegram_token", "123:unit-test")
    monkeypatch.setattr(settings, "notify_flash_telegram_chat", "-100")
    monkeypatch.setattr(settings, "clip_loudnorm", False)
    monkeypatch.setattr(settings, "clip_remove_silence", False)
    monkeypatch.setattr(settings, "clip_preset", "ultrafast")
    monkeypatch.setattr(settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    settings_store.set_bool("biliup_enabled", True)
    monkeypatch.setattr(delivery, "_accepting", False)


def _source(tmp_path: Path) -> Path:
    path = tmp_path / "recording.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x90:r=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-t",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _seed(
    source: Path,
    *,
    score: float = 0.9,
    status: str = "recording",
    reanalysis: bool = False,
    linked: bool = True,
    rollback: bool = False,
) -> int:
    start = datetime.now(UTC) - timedelta(seconds=24)
    end = start + timedelta(seconds=22)
    with get_session() as db:
        room = LiveRoom(input_url="flash", room_id=777, authorized=True)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status=status, started_at=start)
        db.add(session)
        db.flush()
        segment = RawSegment(
            session_id=session.id, seq=0, file_path=str(source), start_ts=start, end_ts=end, duration_s=22
        )
        db.add(segment)
        db.flush()
        task = SegmentTask(
            session_id=session.id,
            segment_id=segment.id,
            stage="analyzing",
            context_json='{"reanalysis":{}}' if reanalysis else None,
        )
        db.add(task)
        db.flush()
        assert session.id is not None
        c = _get_or_create_candidate(
            db,
            "flash-id",
            session.id,
            start + timedelta(seconds=11),
            start,
            end,
            score,
            0,
            score,
            "{}",
            "test",
            "pending",
            live_task=task,
        )
        assert c.id is not None
        cid = c.id
        event_id = _get_or_create_event(
            db, cid, session.id, start, end, score, 0, score, "{}", "test", segment_id=segment.id
        )
        if linked:
            task.candidate_id, task.event_id, task.stage = cid, event_id, "awaiting_review"
        else:
            task.stage = "completed"
        db.add(task)
        db.flush()
        if rollback:
            db.rollback()
    return cid


@pytest.mark.parametrize(
    ("score", "status", "reanalysis", "rollback"),
    [
        (0.899, "recording", False, False),
        (0.98, "stopped", False, False),
        (0.98, "recording", True, False),
        (0.98, "recording", False, True),
    ],
)
def test_uncommitted_or_ineligible_candidates_are_not_notified(
    flash: None, tmp_path: Path, score: float, status: str, reanalysis: bool, rollback: bool
) -> None:
    _seed(tmp_path / "not-opened", score=score, status=status, reanalysis=reanalysis, rollback=rollback)
    with get_session() as db:
        assert not db.exec(select(AppSetting).where(AppSetting.key_prefix(_flash._PREFIX))).all()


class _Receiver:
    requests: list[tuple[str, str, dict[str, object]]]

    def __init__(self, host: str, *args: object, **kwargs: object) -> None:
        self.host = host
        self.status = 200

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        assert method == "POST"
        self.requests.append((self.host, path, json.loads(body)))

    def getresponse(self) -> _Receiver:
        return self

    def read(self, limit: int) -> bytes:
        return {
            "127.0.0.1": b'{"status":"ok","retcode":0}',
            "discord.com": b'{"id":"123"}',
            "api.telegram.org": b'{"ok":true}',
            "api.day.app": b'{"code":200}',
        }[self.host]

    def close(self) -> None:
        pass


def test_real_preview_and_channel_receipts_are_consumed_once(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "notify_flash_qq_token", "testing")
    monkeypatch.setattr(settings, "notify_flash_qq_group", "333")
    monkeypatch.setattr(settings, "notify_flash_discord_secret", "https://discord.com/api/webhooks/123/test")
    monkeypatch.setattr(settings, "notify_flash_bark_token", "device")
    monkeypatch.setattr(_flash, "HTTPSConnection", _Receiver)
    monkeypatch.setattr(_flash, "HTTPConnection", _Receiver)
    _Receiver.requests = []
    cid = _seed(_source(tmp_path))
    key = _flash._PREFIX + str(cid)
    assert _flash._deliver(key)
    assert not _flash._deliver(key)
    assert {r[0] for r in _Receiver.requests} == {"127.0.0.1", "discord.com", "api.telegram.org", "api.day.app"}
    assert len(_Receiver.requests) == 4
    for _, _, body in _Receiver.requests:
        assert f"https://review.example.org/review/{cid}?flash=1" in json.dumps(body)
        assert "unit-test" not in json.dumps(body)
    assert len(list(tmp_path.rglob("review_previews/*.mp4"))) == 1


@pytest.mark.parametrize(
    "origin",
    ["https://actor@sample.org", "http://example.org", "https://example.org/?auth=unsafe", "https://example.org:99999"],
)
def test_rejects_untrusted_origins(origin: str) -> None:
    with pytest.raises(ValidationError):
        Settings(notify_flash_origin=origin)


def test_confirmation_requires_admin_current_revision_and_live_source(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.web import main

    cid = _seed(_source(tmp_path))
    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "admin-pass")
    monkeypatch.setattr(main, "_REVIEWER_PASSWORDS", {"alice": "alice-pass"})
    admin = ("admin", "admin-pass")
    reviewer = ("alice", "alice-pass")
    path = f"/review/api/{cid}"
    with TestClient(main.app) as client:
        revision = client.get(path, auth=admin).json()["candidate"]["flash_revision"]
        assert "flash_revision" not in client.get(path, auth=reviewer).json()["candidate"]
        assert client.post(path + "/flash", auth=reviewer, json={"revision": revision}).status_code == 403
        with get_session() as db:
            event = db.exec(select(HighlightEvent)).one()
            event.adjusted_start_ts = event.raw_start_ts + timedelta(seconds=5)
            db.add(event)
        assert client.post(path + "/flash", auth=admin, json={"revision": revision}).status_code == 409
        settings_store.set_bool("biliup_enabled", False)
        assert "flash_revision" not in client.get(path, auth=admin).json()["candidate"]
        assert not job_store.list_jobs()


@pytest.mark.parametrize("invalid", ["window", "receiver", "disabled"])
def test_stale_destinations_and_short_windows_are_discarded(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch, invalid: str
) -> None:
    monkeypatch.setattr(_flash, "HTTPSConnection", _Receiver)
    _Receiver.requests = []
    cid = _seed(_source(tmp_path))
    with get_session() as db:
        if invalid == "window":
            event = db.exec(select(HighlightEvent)).one()
            event.adjusted_start_ts = event.raw_end_ts - timedelta(seconds=1)
            db.add(event)
        elif invalid == "receiver":
            db.add(AppSetting(key="notify_flash_telegram_chat", value="-999"))
        else:
            db.add(AppSetting(key="notify_flash_enabled", value="false"))
    key = _flash._PREFIX + str(cid)
    assert not _flash._deliver(key)
    assert not _Receiver.requests
    with get_session() as db:
        assert db.get(AppSetting, key) is None


@pytest.mark.parametrize("linked", [True, False])
async def test_confirmed_peak_renders_and_publishes_exactly_once(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch, linked: bool
) -> None:
    sent: list[list[str]] = []

    def send(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        sent.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", send)
    monkeypatch.setattr(settings, "clip_remove_silence", True)
    cid = _seed(_source(tmp_path), linked=linked)
    with get_session() as db:
        revision = offer(db, db.exec(select(HighlightCandidate)).one(), db.exec(select(HighlightEvent)).one())
    assert revision
    identity = check_request(cid, revision, "admin")
    manager = WebJobManager()
    try:
        job = await manager.enqueue(
            "flash_publish",
            {"candidate_id": cid, "candidate_identity": identity, "revision": revision},
            owner="admin",
            label="闪切",
            cancellable_while_running=False,
        )
        await asyncio.wait_for(asyncio.gather(*tuple(manager._tasks.values())), timeout=60)
        state = job_store.get_job(job["id"])
        assert state and state["status"] == "succeeded", state and state["error"]
        assert len(sent) == 1
        with get_session() as db:
            clip = db.exec(select(FinalClip)).one()
            assert clip.duration_s == pytest.approx(16, abs=0.25)
            assert clip.status == "published"
            event = db.exec(select(HighlightEvent)).one()
            assert (event.adjusted_end_ts - event.adjusted_start_ts).total_seconds() == 16
            if linked:
                from app.pipeline.approval import automatic_publish_error

                assert "禁止自动投稿" in automatic_publish_error(db, db.exec(select(SegmentTask)).one())
            assert db.exec(select(UploadTask)).one().clip_id == clip.id
            from app.publishing._flash import flash_source_matches
            from app.publishing.execution import UploadFile

            proof = UploadFile.inspect(clip.file_path).fingerprint(clip)
            assert flash_source_matches(db, state, clip.id, proof)
            assert not flash_source_matches(db, state, clip.id, "0" * 64)
            db.add(AppSetting(key="notify_flash_enabled", value="false"))
            db.flush()
            assert not flash_source_matches(db, state, clip.id, proof)
            assert offer(db, db.exec(select(HighlightCandidate)).one(), db.exec(select(HighlightEvent)).one()) is None
    finally:
        await manager.stop()
