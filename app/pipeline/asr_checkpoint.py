# ruff: noqa: D100
from __future__ import annotations

import hashlib
import io
import json
import os
import wave
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select

from app.analysis.transcription.backends import FunASRBackend
from app.analysis.transcription.models import ASRTranscriptResult, transcript_from_payload
from app.analysis.transcription.qwen import QwenASRBackend
from app.analysis.transcription.remote import RemoteChunk
from app.analysis.transcription.speech_evidence import require_final_result
from app.db.entities import AppSetting, SegmentTask
from app.db.session import get_session
from app.pipeline.lease import TaskLease, require_current_lease


class CheckpointValue(BaseModel):
    """不含模型凭据的版本化断点，完整归属由外部键和租约共同确定。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(default=1, ge=1, le=1)
    payload: dict[str, object]


def _installed_models(selected: dict[str, str]) -> dict[str, object] | None:
    models_dir = os.environ.get("BLC_MODELS_DIR")
    if not models_dir or not selected:
        return None
    path = Path(models_dir) / "engine-pack-installed.json"
    if not path.is_file():
        return None
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("engines"), dict):
        raise ValueError("已安装模型清单缺少引擎身份，不能恢复 ASR 断点")
    engines: dict[str, object] = {}
    for engine_id in selected.keys() & manifest["engines"].keys():
        record = manifest["engines"][engine_id]
        if not isinstance(record, dict):
            raise ValueError("已安装模型清单的引擎记录无效")
        engines[engine_id] = {key: record.get(key) for key in ("identity", "content_fingerprint", "files")}
    return engines


class ASRCheckpoint:
    """父进程在真实租约下保存原始转写和远端已确认分块。"""

    def __init__(
        self,
        lease: TaskLease,
        audio_path: str,
        settings_payload: dict[str, object],
        prompt: str | None,
        window: tuple[float, float] | None,
        check_cancelled: Callable[[], None],
        *,
        vocabulary: str | None = None,
        alignment_aliases: dict[str, str] | None = None,
        speaker_room: int | None = None,
        pcm: bytes | None = None,
    ) -> None:
        self.lease = lease
        audio_hash = hashlib.sha256()
        if pcm is None:
            with wave.open(audio_path, "rb") as audio:
                audio_hash.update(str(audio.getparams()).encode())
                while block := audio.readframes(65536):
                    check_cancelled()
                    audio_hash.update(block)
        else:
            # 复用历史 WAV 断点的参数摘要，仅在内存构造头部。
            with wave.open(io.BytesIO(), "wb") as header:
                header.setparams((1, 2, 16000, len(pcm) // 2, "NONE", "not compressed"))
                audio_hash.update(str(header.getparams()).encode())
            view = memoryview(pcm)
            for offset in range(0, len(view), 131072):
                check_cancelled()
                audio_hash.update(view[offset : offset + 131072])
        primary = settings_payload["asr_primary"]
        selected: dict[str, str] = {}
        if primary == "funasr_nano":
            selected["funasr_nano"] = FunASRBackend().nano_identity
        elif primary == "qwen3_asr":
            selected["qwen3_asr"] = QwenASRBackend().identity
        if selected and settings_payload.get("asr_sensevoice") and settings_payload.get("asr_sensevoice_enabled"):
            selected["sensevoice"] = FunASRBackend().sensevoice_identity
        relevant_settings = {
            key: value
            for key, value in settings_payload.items()
            if key in {"asr_primary", "asr_vad_enabled"}
            or (selected and key in {"asr_primary_device", "asr_vad_max_segment_s"})
            or (key == "asr_auxiliary_device" and "sensevoice" in selected)
            or (primary == "openai_compatible" and key.startswith("asr_remote_"))
        }
        identity = {
            "pcm": audio_hash.hexdigest(),
            "prompt": prompt,
            **({"vocabulary": vocabulary} if vocabulary else {}),
            "window": window,
            "settings": relevant_settings,
            "installed_models": _installed_models(selected),
            "models": selected,
            "vad": "silero-vad:6.3:16k-sequence" if settings_payload.get("asr_vad_enabled") else None,
        }
        with get_session() as db:
            require_current_lease(db, lease)
            task = db.get(SegmentTask, lease.task_id)
            assert task is not None
            identity.update(session_id=task.session_id, segment_id=task.segment_id)
        # 只持久化摘要，解析后的连接配置及密钥不写入断点或日志。
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
        ).hexdigest()
        self.prefix = f"asr_checkpoint:v1:{lease.task_id}:{digest}:"
        self.raw_prefix = self.prefix
        if settings_payload.get("asr_forced_alignment"):
            from app.models.optional_assets import alignment_identity

            # 本地对齐变化只影响最终结果，不让已计费的远程语音分块失效。
            inputs: list[object] = [digest, alignment_identity()]
            if alignment_aliases:
                inputs.append(list(alignment_aliases.items()))
            aligned = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
            self.raw_prefix = f"asr_checkpoint:v1:{lease.task_id}:{aligned}:"
        if settings_payload.get("asr_speaker_labels"):
            from app.analysis.transcription.speakers import speaker_identity

            features = json.dumps((self.raw_prefix, speaker_identity(speaker_room))).encode()
            self.raw_prefix = f"asr_checkpoint:v1:{lease.task_id}:{hashlib.sha256(features).hexdigest()}:"

    def raw(self) -> ASRTranscriptResult | None:
        """读取当前输入和配置对应的完整原始结果，再走现有终态校验。"""
        with get_session() as db:
            require_current_lease(db, self.lease)
            row = db.get(AppSetting, self.raw_prefix + "raw")
            payload = CheckpointValue.model_validate_json(row.value).payload if row is not None else None
        return require_final_result(transcript_from_payload(payload)) if payload is not None else None

    def chunks(self) -> list[dict[str, object]]:
        """仅返回相同输入身份下已经提交成功的块。"""
        with get_session() as db:
            require_current_lease(db, self.lease)
            rows = db.exec(select(AppSetting).where(AppSetting.key_prefix(self.prefix + "chunk:"))).all()
            return [
                RemoteChunk.model_validate(CheckpointValue.model_validate_json(row.value).payload).model_dump()
                for row in rows
            ]

    def save_raw(self, result: ASRTranscriptResult) -> None:
        """原始结果提交后才进入 aliases、质量评估和文本后处理。"""
        self._save("raw", asdict(require_final_result(result)))

    def save_chunk(self, payload: dict[str, object]) -> None:
        """确认块结构后，以当前完整租约提交；失败时不能向子进程确认。"""
        chunk = RemoteChunk.model_validate(payload)
        self._save(f"chunk:{chunk.index}", chunk.model_dump())

    def _save(self, suffix: str, payload: dict[str, object]) -> None:
        encoded = CheckpointValue(payload=payload).model_dump_json()
        with get_session() as db:
            require_current_lease(db, self.lease)
            key = (self.raw_prefix if suffix == "raw" else self.prefix) + suffix
            row = db.get(AppSetting, key)
            if row is None:
                row = AppSetting(key=key)
            row.value = encoded
            row.updated_at = datetime.now(UTC)
            db.add(row)
