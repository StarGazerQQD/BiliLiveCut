"""审片边界调整和版本化重渲染回归测试。"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import select  # noqa: E402

from app.core.paths import resolve_storage_path  # noqa: E402

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def _seed_candidate(tmp_path: Path) -> tuple[int, datetime]:
    """创建带完整录像覆盖范围的候选。"""
    from app.db.entities import (
        HighlightCandidate,
        HighlightEvent,
        LiveRoom,
        RawSegment,
        RecordingSession,
        SessionStatus,
    )
    from app.db.session import get_session

    base = datetime.now(UTC).replace(microsecond=0)
    media_path = tmp_path / "recording.ts"
    media_path.touch()
    with get_session() as db:
        room = LiveRoom(input_url="test", room_id=100, authorized=True)
        db.add(room)
        db.flush()
        session = RecordingSession(
            room_id=room.id,
            status=SessionStatus.STOPPED,
            ended_at=base + timedelta(seconds=100),
        )
        db.add(session)
        db.flush()
        db.add(
            RawSegment(
                session_id=session.id,
                seq=0,
                file_path=str(media_path),
                start_ts=base,
                end_ts=base + timedelta(seconds=100),
                duration_s=100,
            )
        )
        candidate = HighlightCandidate(
            session_id=session.id,
            peak_ts=base + timedelta(seconds=25),
            start_ts=base + timedelta(seconds=10),
            end_ts=base + timedelta(seconds=40),
            highlight_score=0.9,
            dedup_hash=f"review-boundary-{session.id}",
        )
        db.add(candidate)
        db.flush()
        candidate_id = candidate.id
        assert candidate_id is not None
        db.add(
            HighlightEvent(
                candidate_id=candidate_id,
                session_id=session.id,
                raw_start_ts=candidate.start_ts,
                raw_end_ts=candidate.end_ts,
            )
        )
    return candidate_id, base


def test_clip_at_recorded_file_end_preserves_microsecond_boundary(temp_db: None, tmp_path: Path) -> None:
    from app.clipping.core import validate_clip_boundary
    from app.db.session import get_session
    from app.recording.segments import register_segment

    end = datetime(2026, 12, 4, 2, 6, 51, 3, tzinfo=UTC)
    duration = 50.1
    with get_session() as db:
        segment, _ = register_segment(db, 7, tmp_path / "part.flv", duration=duration, ended_at=end, size=1024)
        segment_id = segment.id
    start = end - timedelta(seconds=duration)
    assert [s.id for s in validate_clip_boundary(7, start, end, max_duration_s=60)] == [segment_id]
    with pytest.raises(ValueError, match="剪辑终点晚于"):
        validate_clip_boundary(7, start, end + timedelta(microseconds=1), max_duration_s=60)


def test_approved_subtitles_keep_the_adjusted_source_after_later_edit(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.source_history import append_revision
    from app.clipping.approved_sources import for_render
    from app.clipping.core import _build_srt
    from app.db.entities import HighlightEvent, RawSegment, Transcript
    from app.db.session import get_session
    from app.pipeline.approval import approve_event_and_task

    candidate, base = _seed_candidate(tmp_path)
    start, end = base + timedelta(seconds=12), base + timedelta(seconds=35)
    with get_session() as db:
        segment = db.exec(select(RawSegment)).one()
        segment.end_ts = None
        db.add(segment)
        transcript = Transcript(
            segment_id=segment.id, final_text="原字幕", words_json=json.dumps([{"w": "原字幕", "start": 15, "end": 20}])
        )
        db.add(transcript)
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate)).one()
        event.adjusted_start_ts, event.adjusted_end_ts = start, end
        db.add(event)
        assert approve_event_and_task(task_id=None, event_id=event.id, approved_by="admin", source="human", db=db)
        snapshot = for_render(db, event, start, end)
        assert snapshot and len(snapshot.revisions) == 1
    with get_session() as db:
        transcript = db.exec(select(Transcript)).one()
        transcript.final_text = "新版"
        transcript.words_json = json.dumps([{"w": "新版", "start": 15, "end": 20}])
        append_revision(db, transcript, "manual", actor="admin")
        db.add(transcript)
    assert "原字幕" in _build_srt([segment], 12, 23, snapshot)
    assert "新版" in _build_srt([segment], 12, 23)

    from app.web.main import app

    path = f"/review/api/{candidate}"
    with TestClient(app) as client:
        for decision in ("rejected", "approved_collection"):
            response = client.post(path + "/review", json={"decision": decision, "reason": "复审"})
            assert response.status_code == 200, response.text
        with get_session() as db:
            event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate)).one()
            recent = for_render(db, event, start, end)
            assert recent and recent.revisions != snapshot.revisions
        for status in ("rejected", "approved_solo"):
            undone = client.post(path + "/undo")
            assert undone.status_code == 200, undone.text
            assert undone.json()["review_status"] == status
        with get_session() as db:
            event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate)).one()
            assert for_render(db, event, start, end) == snapshot


def test_manual_selection_retries_split_merge_and_protects_sample_groups(temp_db: None, tmp_path: Path) -> None:
    from uuid import uuid4

    from fastapi import FastAPI

    from app.db.entities import HighlightCandidate, HighlightEvent
    from app.db.session import get_session
    from app.web.routers.segments import router

    candidate, _ = _seed_candidate(tmp_path)
    with get_session() as db:
        sid = db.get_one(HighlightCandidate, candidate).session_id
    api = FastAPI()
    api.include_router(router)
    path = f"/sessions/{sid}"
    with TestClient(api) as client:
        request = {
            "action": "add",
            "operation_id": str(uuid4()),
            "start_s": 10,
            "end_s": 40,
            "reason": "安静的规则讲解",
            "goal": "explanation",
        }

        def edit(body: dict[str, object]) -> list[int]:
            response = client.post(path + "/editorial-selections", json=body)
            assert response.status_code == 200, response.text
            return response.json()

        added = edit(request)
        assert edit(request) == added
        conflict = client.post(path + "/editorial-selections", json={**request, "reason": "另一操作"})
        assert conflict.status_code == 409
        parts = edit(
            {"action": "split", "operation_id": str(uuid4()), "parents": added, "cut_s": 22, "reason": "拆分两个解释"}
        )
        assert len(parts) == 2
        merged = edit({"action": "merge", "operation_id": str(uuid4()), "parents": parts, "reason": "完整说明"})
        assert len(merged) == 1
        assert client.get(path + "/editorial-sample").json() == "tuning"
        assert client.put(path + "/editorial-sample?split=holdout").status_code == 409
    with get_session() as db:
        assert len(db.exec(select(HighlightEvent)).all()) == 5


def test_cli_transcribe_preserves_provider_sentence_timing(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from app.analysis.transcription.isolated import IsolatedPipeline
    from app.analysis.transcription.models import ASRSegmentResult, ASRTranscriptResult
    from app.cli import app
    from app.db.entities import RawSegment, Transcript
    from app.db.session import get_session

    _seed_candidate(tmp_path)
    with get_session() as db:
        segment = db.exec(select(RawSegment)).one()
        segment_id = segment.id
        segment.end_ts = None
        db.add(segment)
    text = "现在开始测试语句定位"

    def recognize(self: IsolatedPipeline, path: str, *, initial_prompt: str | None = None) -> ASRTranscriptResult:
        return ASRTranscriptResult(
            text=text,
            segments=[ASRSegmentResult(2, 4, text, metadata={"timestamp_source": "provider"})],
        )

    monkeypatch.setattr(IsolatedPipeline, "transcribe", recognize)
    result = CliRunner().invoke(app, ["transcribe", str(segment_id)])
    with get_session() as db:
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == segment_id)).one()
        assert json.loads(transcript.auxiliary_json)["asr_timing"] == {
            "scope": "full_segment",
            "coordinate": "source_segment_seconds",
            "precision": "sentence",
            "start": 0,
            "end": 100,
            "sentences": [{"text": text, "start": 2, "end": 4}],
        }
        assert json.loads(transcript.words_json) == []
    assert result.exit_code == 0 and text in result.output


@pytest.mark.parametrize("entry", ["review", "copy", "fixed_hotspot", "fixed_segment"])
@pytest.mark.parametrize("owned", [True, False])
def test_overlapping_sources_only_supply_selected_clip_text(
    temp_db: None, tmp_path: Path, entry: str, owned: bool
) -> None:
    from app.analysis.editorial_evidence import build_segment_input
    from app.analysis.editorial_review_sources import (
        event_review_source,
        load_fixed_clip_input,
        media_bounds_accessible,
    )
    from app.db.entities import HighlightEvent, HotspotEvent, RawSegment, Transcript
    from app.db.session import get_session
    from app.publishing.copywriter import gather_clip_text
    from app.web.main import app

    candidate_id, base = _seed_candidate(tmp_path)
    (tmp_path / "recording.ts").write_bytes(b"selected source")
    (tmp_path / "other.ts").write_bytes(b"other source")
    start, peak, end = (base + timedelta(seconds=s) for s in (10, 25, 40))
    with get_session() as db:
        selected = db.exec(select(RawSegment)).one()
        segment_id, session_id = selected.id, selected.session_id
        other = RawSegment(
            session_id=session_id,
            seq=1,
            file_path=str(tmp_path / "other.ts"),
            start_ts=base,
            end_ts=selected.end_ts,
            duration_s=100,
        )
        db.add(other)
        db.flush()
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).one()
        event.segment_id = segment_id if owned else None
        db.add(event)
        hotspot = HotspotEvent(
            session_id=session_id,
            event_key="overlap",
            candidate_id=candidate_id,
            start_ts=start,
            peak_ts=peak,
            end_ts=end,
            transcript_text="其他来源的窗口摘录",
            evidence_json=json.dumps(
                {
                    "items": [
                        {
                            "id": "wrong-file",
                            "type": "asr",
                            "start_ts": start.isoformat(),
                            "end_ts": end.isoformat(),
                            "detail": {"segment_id": other.id},
                            "excerpts": ["其他来源的窗口摘录"],
                        }
                    ]
                }
            ),
        )
        db.add(hotspot)
        db.flush()
        hotspot_id = hotspot.id
        for row, word in [(selected, "保留这句原片发言"), (other, "其他来源发言")]:
            db.add(
                Transcript(
                    segment_id=row.id, final_text=word, words_json=json.dumps([{"w": word, "start": 20, "end": 22}])
                )
            )
    if entry == "review":
        with TestClient(app) as client:
            result = client.get(f"/review/api/{candidate_id}").json()
            assert result["source_location"]["status"] == ("located" if owned else "ambiguous")
            text = result["transcript"]["text"] if result["transcript"] else ""
    elif entry == "copy":
        text, _ = gather_clip_text(candidate_id)
    else:
        with get_session() as db:
            source = (
                build_segment_input(db, segment_id, start_ts=start, end_ts=end, peak_ts=peak, metrics={}, danmaku=[])
                if entry == "fixed_segment"
                else event_review_source(db, hotspot_id, None)
            )
            assert source is not None
            assert media_bounds_accessible(db, source, start, end) == (owned or entry == "fixed_segment")
        assert all("其他来源" not in part for item in source.evidence for part in item.excerpts)
        fixed = load_fixed_clip_input(source, source.target.bounds)
        assert fixed.truncated == (not owned and entry == "fixed_hotspot")
        text = "\n".join(part for evidence in fixed.evidence for part in evidence.excerpts)
    assert text == ("保留这句原片发言" if owned or entry == "fixed_segment" else "")


def test_final_review_requires_the_selected_file_and_its_physical_duration(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.editorial_review_sources import media_bounds_accessible
    from app.db.entities import RawSegment
    from app.db.session import get_session
    from tests.unit.test_editorial_contracts import _source

    _, base = _seed_candidate(tmp_path)
    other = tmp_path / "overlap.ts"
    other.write_bytes(b"other file")
    start, end = base + timedelta(seconds=10), base + timedelta(seconds=40)
    with get_session() as db:
        row = db.exec(select(RawSegment)).one()
        db.add(RawSegment(session_id=row.session_id, seq=1, file_path=str(other), start_ts=base, end_ts=row.end_ts))
        source = _source(
            target={
                "kind": "segment",
                "session_id": row.session_id,
                "target_id": row.id,
                "target_key": "test",
                "bounds": {"start_s": 10, "end_s": 40},
                "peak_s": 25,
            },
            window={"start_s": 0, "end_s": 100},
            evidence=[],
        )
        db.flush()
        assert not media_bounds_accessible(db, source, start, end)
        Path(row.file_path).write_bytes(b"selected file")
        assert media_bounds_accessible(db, source, start, end)
        row.duration_s = 30
        db.add(row)
        db.flush()
        assert not media_bounds_accessible(db, source, start, end)


def test_review_keeps_registered_transcript_when_session_header_is_missing(temp_db: None, tmp_path: Path) -> None:
    from app.db.entities import RawSegment, RecordingSession, Transcript
    from app.db.session import get_session
    from app.web.main import app

    candidate_id, _ = _seed_candidate(tmp_path)
    with get_session() as db:
        segment = db.exec(select(RawSegment)).one()
        db.add(
            Transcript(
                segment_id=segment.id,
                final_text="来听这句",
                words_json=json.dumps([{"w": "来听这句", "start": 11, "end": 12}]),
            )
        )
        db.delete(db.get(RecordingSession, segment.session_id))
    response = TestClient(app).get(f"/review/api/{candidate_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["source_location"] is None
    assert data["transcript"]["text"] == "来听这句"


def test_adjust_boundary_accepts_json_and_persists(temp_db: None, tmp_path: Path) -> None:
    """边界接口接收前端 JSON,校验后持久化并能在审片数据中恢复。"""
    from app.db.entities import HighlightEvent
    from app.db.session import get_session
    from app.web.main import app

    candidate_id, base = _seed_candidate(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            f"/review/api/{candidate_id}/adjust",
            json={"adjust_s": -5, "side": "start"},
        )
        assert response.status_code == 200
        expected_start = (base + timedelta(seconds=5)).replace(tzinfo=None)
        assert response.json()["adjusted_start_ts"] == expected_start.isoformat()
        assert response.json()["duration_s"] == 35

        review_data = client.get(f"/review/api/{candidate_id}").json()
        assert review_data["boundary"]["adjusted_start_ts"] == expected_start.isoformat()

    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).one()
        assert event.adjusted_start_ts == expected_start


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"adjust_s": 31, "side": "start"}, "起点必须早于终点"),
        ({"adjust_s": 61, "side": "end"}, "终点晚于现有录像范围"),
    ],
)
def test_adjust_boundary_rejects_invalid_range(
    temp_db: None,
    tmp_path: Path,
    payload: dict[str, object],
    message: str,
) -> None:
    """交叉边界和越过录像范围的调整不会落库。"""
    from app.web.main import app

    candidate_id, _ = _seed_candidate(tmp_path)
    with TestClient(app) as client:
        response = client.post(f"/review/api/{candidate_id}/adjust", json=payload)
    assert response.status_code == 422
    assert message in response.json()["detail"]


def test_adjust_boundary_rejects_unknown_side(temp_db: None, tmp_path: Path) -> None:
    """未知边界类型由请求模型直接拒绝。"""
    from app.web.main import app

    candidate_id, _ = _seed_candidate(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            f"/review/api/{candidate_id}/adjust",
            json={"adjust_s": 1, "side": "middle"},
        )
    assert response.status_code == 422


def test_rerender_uses_committed_adjusted_boundary_and_versioned_path(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """通过真实 HTTP 作业及 FFmpeg 核验已提交边界与独立版本。"""
    from app.core.config import settings
    from app.db.entities import FinalClip, UploadTask
    from app.db.session import get_session
    from app.web.main import app

    candidate_id, base = _seed_candidate(tmp_path)
    monkeypatch.setattr(settings, "clip_loudnorm", False)
    monkeypatch.setattr(settings, "clip_remove_silence", False)
    monkeypatch.setattr(settings, "clip_preset", "ultrafast")
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x90:r=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-t",
            "100",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            str(tmp_path / "recording.ts"),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    with TestClient(app) as client:
        adjusted = client.post(
            f"/review/api/{candidate_id}/adjust",
            json={"adjust_s": -4, "side": "start"},
        )
        assert adjusted.status_code == 200
        response = client.post(f"/review/api/{candidate_id}/rerender")
        assert response.status_code == 200
        accepted = response.json()
        assert accepted["status"] == "accepted" and accepted["job"]["type"] == "review_rerender"
        payload = accepted["job"]["payload"]
        assert payload["candidate_id"] == candidate_id
        assert datetime.fromisoformat(payload["start_ts"]) == (base + timedelta(seconds=6)).replace(tzinfo=None)
        assert datetime.fromisoformat(payload["end_ts"]) == (base + timedelta(seconds=40)).replace(tzinfo=None)
        deadline = time.monotonic() + 60
        while True:
            status = client.get(f"/api/jobs/{accepted['job']['id']}")
            assert status.status_code == 200
            state = status.json()
            if state["status"] in {"succeeded", "failed", "cancelled"}:
                break
            assert time.monotonic() < deadline, state
            time.sleep(0.05)
        assert state["status"] == "succeeded", state
        assert state["result"]["version"] == accepted["version"]
        assert accepted["version"].startswith("review-")
        with get_session() as db:
            clip = db.get(FinalClip, state["result"]["clip_id"])
            assert clip.candidate_id == candidate_id
            assert clip.duration_s == pytest.approx(34, abs=0.3)
            assert resolve_storage_path(clip.file_path).stat().st_size > 0
            assert f"job_{state['id']}_{state['attempt']}_" in Path(clip.file_path).stem
            assert db.exec(select(UploadTask)).all() == []


def test_validate_clip_boundary_rejects_recording_gap(temp_db: None, tmp_path: Path) -> None:
    """跨越真实录像缺口的剪辑边界必须被拒绝。"""
    from app.clipping.core import validate_clip_boundary
    from app.db.entities import LiveRoom, RawSegment, RecordingSession
    from app.db.session import get_session

    base = datetime.now(UTC).replace(microsecond=0)
    with get_session() as db:
        room = LiveRoom(input_url="gap", room_id=101, authorized=True)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id)
        db.add(session)
        db.flush()
        for seq, start, end in ((0, 0, 10), (1, 15, 30)):
            path = tmp_path / f"gap-{seq}.ts"
            path.touch()
            db.add(
                RawSegment(
                    session_id=session.id,
                    seq=seq,
                    file_path=str(path),
                    start_ts=base + timedelta(seconds=start),
                    end_ts=base + timedelta(seconds=end),
                    duration_s=end - start,
                )
            )
        session_id = session.id
    assert session_id is not None

    with pytest.raises(ValueError, match="录像缺口"):
        validate_clip_boundary(
            session_id,
            base + timedelta(seconds=5),
            base + timedelta(seconds=20),
            max_duration_s=180,
        )


@pytest.mark.parametrize(
    "first_duration,second_start,owner,begin,end,expected,error",
    [
        (10, 10, None, 5, 15, [0, 1], None),
        (10, 10, None, 10, 15, [1], None),
        (9.5, 10, None, 5, 15, [], "缺口"),
        (10, 10.5, None, 5, 15, [], "缺口"),
        (10, 5, None, 6, 9, [], "重叠"),
        (10, 5, 1, 6, 9, [1], None),
        (10, 5, 0, 4, 9, [0], None),
        (10, 5, 0, 4, 14, [], "拼接"),
        (11, 10, None, 5, 15, [], "拼接"),
    ],
)
def test_render_boundaries_use_the_registered_media_spans(
    temp_db: None,
    tmp_path: Path,
    first_duration: float,
    second_start: float,
    owner: int | None,
    begin: int,
    end: int,
    expected: list[int],
    error: str | None,
) -> None:
    from app.clipping.core import validate_clip_boundary
    from app.db.entities import HighlightCandidate, HighlightEvent, RawSegment
    from app.db.session import get_session

    candidate_id, base = _seed_candidate(tmp_path)
    with get_session() as db:
        session_id = db.get(HighlightCandidate, candidate_id).session_id
        first = db.exec(select(RawSegment).where(RawSegment.session_id == session_id)).one()
        first.duration_s = first_duration
        first.end_ts = base + timedelta(seconds=10)
        second = RawSegment(
            session_id=session_id,
            seq=1,
            file_path="other.ts",
            start_ts=base + timedelta(seconds=second_start),
            end_ts=base + timedelta(seconds=20),
            duration_s=20 - second_start,
        )
        db.add(second)
        db.flush()
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).one()
        event.segment_id = (first.id, second.id)[owner] if owner is not None else None
    start_ts, end_ts = base + timedelta(seconds=begin), base + timedelta(seconds=end)
    if error:
        with pytest.raises(ValueError, match=error):
            validate_clip_boundary(session_id, start_ts, end_ts, max_duration_s=180, candidate_id=candidate_id)
    else:
        segments = validate_clip_boundary(session_id, start_ts, end_ts, max_duration_s=180, candidate_id=candidate_id)
        assert [seg.seq for seg in segments] == expected
