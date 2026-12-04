from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from loguru import logger

from app.analysis.model_pool import model_pool
from app.analysis.transcription.pipeline import ASRPipeline
from app.analysis.transcription.progress import set_progress_sink
from app.analysis.transcription.remote import RemoteTranscriptionError
from app.core.config import settings

LogEntry = tuple[str, str, bool]
ProgressEntry = tuple[str, dict[str, object]]


@pytest.fixture()
def captured_logs() -> Iterator[tuple[list[LogEntry], list[ProgressEntry]]]:
    records: list[LogEntry] = []
    events: list[ProgressEntry] = []
    sink = logger.add(
        lambda message: records.append(
            (message.record["level"].name, message.record["message"], message.record["exception"] is not None)
        )
    )
    set_progress_sink(lambda stage, details: events.append((stage, details)))
    try:
        yield records, events
    finally:
        set_progress_sink(None)
        logger.remove(sink)


@pytest.mark.parametrize("primary", ["paraformer", "whisper"])
def test_retired_primary_requires_reselection_without_reporting_completion(
    monkeypatch: pytest.MonkeyPatch,
    pcm_wav: Path,
    captured_logs: tuple[list[LogEntry], list[ProgressEntry]],
    primary: str,
) -> None:
    monkeypatch.setattr(settings, "asr_primary", primary)
    with pytest.raises(ValueError, match="重新选择主引擎"):
        ASRPipeline().transcribe(str(pcm_wav))
    records, events = captured_logs
    assert not model_pool.infos()
    assert not any("fallback_completed" in message for _, message, _ in records)
    assert not any(stage == "fallback_completed" for stage, _ in events)


def test_auxiliary_failure_logs_only_error_type_and_preserves_primary_speech(
    monkeypatch: pytest.MonkeyPatch,
    pcm_wav: Path,
    captured_logs: tuple[list[LogEntry], list[ProgressEntry]],
) -> None:
    class Model:
        def __init__(self, *, model: str, **kwargs: object) -> None:
            if "SenseVoice" in model:
                raise OSError("test-private-value")

        def generate(self, **kwargs: object) -> list[dict[str, str]]:
            return [{"text": "这是一段有清晰起止的测试语音。"}]

    monkeypatch.delenv("BLC_MODELS_DIR", raising=False)
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_sensevoice", True)
    monkeypatch.setattr(settings, "asr_sensevoice_enabled", True)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=Model))
    result = ASRPipeline().transcribe(str(pcm_wav))
    records, events = captured_logs
    assert result.primary_status == "success" and result.result_type == "speech"
    assert result.metadata["sensevoice_status"] == "unavailable"
    assert result.metadata["sensevoice_error_type"] == "OSError"
    assert not result.fallback_backend
    assert any(level == "WARNING" and "OSError" in message and not exc for level, message, exc in records)
    assert any(level == "INFO" and "转写完成" in message for level, message, _ in records)
    assert not any("test-private-value" in message or level == "ERROR" for level, message, _ in records)
    assert not any(stage == "fallback_completed" for stage, _ in events)


def test_remote_failure_propagates_status_without_logging_response_or_success(
    monkeypatch: pytest.MonkeyPatch,
    pcm_wav: Path,
    captured_logs: tuple[list[LogEntry], list[ProgressEntry]],
) -> None:
    requests: list[httpx.Request] = []
    client = httpx.Client

    def unavailable(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/v1/audio/transcriptions"
        return httpx.Response(503, text="test-private-value", request=request)

    def factory(**kwargs: object) -> httpx.Client:
        return client(transport=httpx.MockTransport(unavailable), **kwargs)

    monkeypatch.setattr(settings, "asr_primary", "openai_compatible")
    monkeypatch.setattr(settings, "asr_remote_base_url", "https://asr.example.test/v1")
    monkeypatch.setattr(settings, "asr_remote_model", "fixture-asr")
    monkeypatch.setattr(httpx, "Client", factory)
    with pytest.raises(RemoteTranscriptionError, match="HTTP 503") as caught:
        ASRPipeline().transcribe(str(pcm_wav))
    records, events = captured_logs
    assert len(requests) == 1 and not model_pool.infos()
    assert "test-private-value" not in str(caught.value)
    assert not any("test-private-value" in message or "fallback_completed" in message for _, message, _ in records)
    assert not any(stage == "fallback_completed" for stage, _ in events)


async def test_optional_preload_failure_is_warning(
    temp_db: None,
    monkeypatch: pytest.MonkeyPatch,
    captured_logs: tuple[list[LogEntry], list[ProgressEntry]],
) -> None:
    from app.pipeline.task_worker import TaskWorker

    def unavailable() -> None:
        raise RuntimeError("预加载模型不可用")

    monkeypatch.setattr("app.analysis.transcription.isolated.preload_isolated_models", unavailable)
    await TaskWorker()._preload_models()
    records, _ = captured_logs
    assert any(level == "WARNING" and "ASR 预加载失败" in message for level, message, _ in records)
    assert not any(level == "ERROR" for level, _, _ in records)


def test_unavailable_preload_reports_role_and_releases_model_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.model_pool import preload_models
    from app.pipeline.lifecycle import shutdown_event

    shutdown_event.clear()
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "asr_primary", "qwen3_asr")
    with pytest.raises(RuntimeError, match="role=primary") as failure:
        preload_models(refresh=False)
    assert isinstance(failure.value.__cause__, FileNotFoundError)
    assert all(entry["active_users"] == 0 for entry in model_pool.infos())
