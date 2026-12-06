"""转写阶段提交与幂等回归测试。"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from app.core.paths import resolve_storage_path

if TYPE_CHECKING:
    from pathlib import Path

    from _pytest.monkeypatch import MonkeyPatch


def _seed_claimed_task() -> tuple[int, int]:
    """创建一个持有有效租约的转写任务，返回 ``(task_id, segment_id)``。"""
    from app.db.entities import RawSegment, SegmentTask, TaskStatus
    from app.db.session import get_session

    with get_session() as db:
        segment = RawSegment(session_id=1, seq=0, file_path="test.ts")
        db.add(segment)
        db.flush()
        task = SegmentTask(
            segment_id=segment.id,
            session_id=1,
            stage=TaskStatus.TRANSCRIBING,
            claimed_by="worker-test",
            lease_token="lease-test",
        )
        db.add(task)
        db.flush()
        return task.id, segment.id


def _lease(task_id: int):  # noqa: ANN202
    """构造与 ``_seed_claimed_task`` 匹配的租约。"""
    from app.db.entities import TaskStatus
    from app.pipeline.lease import TaskLease

    return TaskLease(
        task_id=task_id,
        worker_id="worker-test",
        lease_token="lease-test",
        expected_stage=TaskStatus.TRANSCRIBING,
    )


@pytest.mark.parametrize("entry", ["direct", "worker"])
def test_transcription_rejects_another_sessions_external_recording(
    temp_db: None, monkeypatch: MonkeyPatch, tmp_path: Path, entry: str
) -> None:
    from app.analysis.transcription.isolated import IsolatedPipeline
    from app.analysis.transcription.pipeline import transcribe_segment
    from app.core.recording_storage import RecordingStorage
    from app.db.entities import AppSetting, RawSegment, Transcript
    from app.db.session import get_session
    from app.pipeline.workers.transcribe import _load_segment_ctx, transcribe_compute
    from app.recording.registered_media import TranscriptMediaIdentityError
    from app.recording.session_storage import LOCATION_PREFIX, OWNER_FILE, OWNER_PREFIX

    task_id, segment_id = _seed_claimed_task()
    layout = RecordingStorage(raw=str(tmp_path / "external"))
    directory = layout.session_dir(1, tmp_path)
    directory.mkdir(parents=True)
    media = directory / "part.wav"
    media.write_bytes(b"same filename in the wrong session")
    marker = directory / OWNER_FILE
    marker.write_bytes(("b" * 32 + "\n").encode())
    with get_session() as db:
        db.get_one(RawSegment, segment_id).file_path = str(media)
        db.add(AppSetting(key=f"{OWNER_PREFIX}1", value="a" * 32))
        db.add(AppSetting(key=f"{LOCATION_PREFIX}1", value=layout.model_dump_json()))

    def unexpected_inference(*args: object, **kwargs: object) -> None:
        pytest.fail("场次归属冲突时不应调用识别引擎")

    monkeypatch.setattr(IsolatedPipeline, "transcribe", unexpected_inference)
    if entry == "direct":
        with pytest.raises(TranscriptMediaIdentityError, match="身份不符"):
            transcribe_segment(segment_id)
    else:
        result = transcribe_compute(task_id, pipeline=IsolatedPipeline())
        assert "身份不符" in result["error"]
    with get_session() as db:
        assert not db.exec(select(Transcript).where(Transcript.segment_id == segment_id)).all()
    marker.write_bytes(("a" * 32 + "\n").encode())
    assert _load_segment_ctx(segment_id)["file_path"] == str(media)


def test_transcribe_compute_does_not_read_undefined_settings(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    """ASR 成功后应返回可提交结果，不读取不存在的转写版本配置。"""
    import json

    from app.analysis.transcription import pipeline as pipeline_module
    from app.analysis.transcription.models import ASRSegmentResult, ASRTranscriptResult, Word
    from app.pipeline.workers.transcribe import transcribe_compute

    class FakePipeline:
        """返回最小合法主引擎结果的测试管线。"""

        def transcribe(self, audio_path: str, initial_prompt: str | None = None) -> ASRTranscriptResult:
            assert audio_path == str(resolve_storage_path("test.ts"))
            assert initial_prompt is None
            return ASRTranscriptResult(
                text="测试转写",
                final_text="测试转写",
                segments=[
                    ASRSegmentResult(
                        start=0.0,
                        end=1.0,
                        text="测试转写",
                        words=[Word(word="测试", start=0.0, end=1.0)],
                    )
                ],
                backend="paraformer",
                model_id="paraformer-zh",
                language="zh",
            )

    task_id, segment_id = _seed_claimed_task()
    monkeypatch.setattr(pipeline_module, "get_default_pipeline", lambda: FakePipeline())

    result = transcribe_compute(task_id)

    assert result["transcribed"] is True
    assert result["segment_id"] == segment_id
    assert result["text"] == "测试转写"
    assert result["primary_backend"] == "paraformer"
    timing = json.loads(result["auxiliary_json"])["asr_timing"]
    assert timing["scope"] == "full_segment"
    assert timing["precision"] == "unknown"
    assert "text_version" not in result


@pytest.mark.parametrize("shutdown_before_commit", [False, True])
def test_transcribe_compute_stores_clean_text_summary_and_raw_asr(
    temp_db: None,
    monkeypatch: MonkeyPatch,
    shutdown_before_commit: bool,
) -> None:
    """LLM 整理正文供分析使用，同时保留原始 ASR 并把摘要写入辅助元数据。"""
    import json

    import httpx

    from app.analysis.transcription import pipeline as pipeline_module
    from app.analysis.transcription.models import ASRTranscriptResult
    from app.core import settings_store
    from app.models.configuration import save_model_configuration
    from app.pipeline.workers.transcribe import transcribe_compute
    from tests.integration.test_structured_llm import catalog, response

    class FakePipeline:
        def transcribe(self, _audio_path: str, initial_prompt: str | None = None) -> ASRTranscriptResult:
            assert initial_prompt is None
            return ASRTranscriptResult(
                text="原始没有标点的转写",
                final_text="原始没有标点的转写",
                base_text="原始没有标点的转写",
                backend="funasr-nano",
            )

    task_id, _segment_id = _seed_claimed_task()
    monkeypatch.setattr(pipeline_module, "get_default_pipeline", lambda: FakePipeline())
    config = catalog()
    save_model_configuration(
        config.model_copy(
            update={"routes": [route.model_copy(update={"capability": "transcript"}) for route in config.routes]}
        )
    )
    monkeypatch.setattr(settings_store, "transcript_llm_refine_enabled", lambda: True)

    async def send(_transport: httpx.AsyncHTTPTransport, _request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=response('{"clean_text":"整理后的可读转写。","summary":"片段摘要"}'))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)

    result = transcribe_compute(task_id)
    auxiliary = json.loads(result["auxiliary_json"])

    assert result["text"] == "整理后的可读转写。"
    assert result["final_text"] == "原始没有标点的转写"
    assert "transcript_refinement" not in auxiliary
    assert result["refinement_draft"].status == "succeeded"
    from app.pipeline.workers.transcribe import commit_transcript
    from app.web.services.transcripts import list_transcripts

    if shutdown_before_commit:
        from app.core.cancellation import OperationShutdownError, shutdown_event
        from app.db.entities import AppSetting, SegmentTask, TaskStatus, Transcript
        from app.db.session import get_session

        shutdown_event.set()
        try:
            with pytest.raises(OperationShutdownError):
                commit_transcript(_lease(task_id), result, 1)
            with get_session() as db:
                assert db.exec(select(Transcript)).all() == []
                assert db.get(AppSetting, f"transcript_refinement:v1:{_segment_id}") is None
                assert db.get(SegmentTask, task_id).stage == TaskStatus.TRANSCRIBING
        finally:
            shutdown_event.clear()
        return
    commit_transcript(_lease(task_id), result, 1)
    stored = list_transcripts()[0]
    assert stored["text"] == "整理后的可读转写。"
    assert stored["raw_text"] == "原始没有标点的转写"
    assert stored["llm_refined"] is True


def test_transcribe_compute_persists_degenerate_text_as_degraded_without_llm(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    """所有 ASR 都退化时不调用 LLM，但作为 degraded 证据继续落库。"""
    import json

    from app.analysis.transcription import pipeline as pipeline_module
    from app.analysis.transcription.models import ASRTranscriptResult
    from app.pipeline.workers.transcribe import transcribe_compute

    class FakePipeline:
        def transcribe(self, _audio_path: str, initial_prompt: str | None = None) -> ASRTranscriptResult:
            assert initial_prompt is None
            repeated = "等一下我们先看看" * 20
            return ASRTranscriptResult(text=repeated, final_text=repeated, backend="whisper")

    from app.analysis import llm

    def fail_refine(_text: str, **_kwargs: object) -> None:
        raise AssertionError("退化文本不得进入 LLM")

    task_id, segment_id = _seed_claimed_task()
    monkeypatch.setattr(pipeline_module, "get_default_pipeline", lambda: FakePipeline())
    monkeypatch.setattr(llm, "refine_transcript", fail_refine)

    result = transcribe_compute(task_id)

    assert result["transcribed"] is True
    assert result["segment_id"] == segment_id
    assert result["final_text"] == "等一下我们先看看" * 20
    quality = json.loads(result["auxiliary_json"])["asr_quality"]
    assert quality["state"] == "degraded"
    assert quality["reason"] == "degenerate_repetition"


def test_commit_transcript_advances_without_nonexistent_task_field(temp_db: None) -> None:
    """新转写应落库并推进任务，不依赖不存在的 ``task.transcript_id``。"""
    from app.db.entities import RawSegment, SegmentStatus, SegmentTask, TaskStatus, Transcript
    from app.db.session import get_session
    from app.pipeline.workers.transcribe import commit_transcript

    task_id, segment_id = _seed_claimed_task()
    commit_transcript(
        _lease(task_id),
        {
            "segment_id": segment_id,
            "text": "测试转写",
            "final_text": "测试转写",
            "language": "zh",
            "words_json": "[]",
        },
        12,
    )

    with get_session() as db:
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == segment_id)).one()
        task = db.get(SegmentTask, task_id)
        segment = db.get(RawSegment, segment_id)
        assert transcript.final_text == "测试转写"
        assert task is not None and task.stage == TaskStatus.TRANSCRIBED
        assert segment is not None and segment.status == SegmentStatus.TRANSCRIBED


def test_commit_transcript_reuses_existing_transcript(temp_db: None) -> None:
    """幂等重试应复用已有转写并修复片段、任务状态。"""
    from app.db.entities import RawSegment, SegmentStatus, SegmentTask, TaskStatus, Transcript
    from app.db.session import get_session
    from app.pipeline.workers.transcribe import commit_transcript

    task_id, segment_id = _seed_claimed_task()
    with get_session() as db:
        db.add(Transcript(segment_id=segment_id, final_text="已有转写"))

    commit_transcript(_lease(task_id), {"segment_id": segment_id, "text": "不应重复写入"}, 8)

    with get_session() as db:
        transcripts = db.exec(select(Transcript).where(Transcript.segment_id == segment_id)).all()
        task = db.get(SegmentTask, task_id)
        segment = db.get(RawSegment, segment_id)
        assert [item.final_text for item in transcripts] == ["已有转写"]
        assert task is not None and task.stage == TaskStatus.TRANSCRIBED
        assert segment is not None and segment.status == SegmentStatus.TRANSCRIBED


def test_commit_transcript_rejects_deleted_source_segment(temp_db: None) -> None:
    """提交阶段找不到原始片段时不得写入无来源的转写。"""
    from app.db.entities import RawSegment, SegmentTask, TaskStatus, Transcript
    from app.db.session import get_session
    from app.pipeline.workers.transcribe import commit_transcript

    task_id, segment_id = _seed_claimed_task()
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        assert segment is not None
        db.delete(segment)

    commit_transcript(
        _lease(task_id),
        {"segment_id": segment_id, "session_id": 1, "text": "不得落库"},
        8,
    )

    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        transcripts = db.exec(select(Transcript).where(Transcript.segment_id == segment_id)).all()

    assert task is not None
    assert task.stage == TaskStatus.FAILED
    assert task.error_is_permanent is True
    assert task.last_error == "transcribe compute result source mismatch"
    assert transcripts == []
