# ruff: noqa: D100
from __future__ import annotations

import threading
import wave
from functools import lru_cache, partial
from importlib.util import find_spec
from typing import TYPE_CHECKING

import numpy as np
from loguru import logger

from app.accelerators.dispatcher import fast_cosine_similarity
from app.analysis.transcription.onnx_runtime import create_governed_onnx_session, governed_onnx_threads
from app.analysis.transcription.vad import read_pcm, speech_spans
from app.core.cancellation import OperationCancelledError, check_cancellation
from app.models.optional_assets import SPEAKER_DEPS, SPEAKER_REVISION, speaker_directory, stamp, verify_speakers

Vector = dict[str, float]

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import onnxruntime as ort
    from numpy.typing import NDArray

    from app.analysis.transcription.audio_normalization import NormalizedAudioBuffer
    from app.analysis.transcription.models import ASRTranscriptResult
    from app.models.optional_assets import Stamp

    ProfileReader = Callable[[Path, Stamp], tuple[Vector, ...]]

_RATE = 16000
_MODEL = "campplus_zh.onnx"
_MAX_GUESTS = 8
_RESOURCE_LOCK = threading.Lock()


def _references(room: int | None) -> list[tuple[str, Path]]:
    if type(room) is not int or room <= 0:
        return []
    base = speaker_directory().parent / "speaker_profiles" / f"bilibili-{room}"
    files = []
    for role in ("host", "game_audio"):
        folder = base / role
        if folder.resolve() != folder:
            raise ValueError("参考音频目录不能是链接")
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.wav"))[:4]:
            if path.resolve() != path or not path.is_file() or path.stat().st_size > 1_000_000:
                raise ValueError("说话人参考文件无效")
            files.append((role, path))
    return files


def speaker_identity(room: int | None) -> tuple[object, ...]:
    """仅用于本地断点摘要，区分同音频在不同房间、不同参考样本下的分析。"""
    missing = tuple(name for name in SPEAKER_DEPS if find_spec(name) is None)
    try:
        model = stamp(speaker_directory() / _MODEL)
        profiles = [(role, path.name, stamp(path)) for role, path in _references(room)]
    except (ValueError, OSError) as exc:
        return (SPEAKER_REVISION, room, missing, type(exc).__name__)
    return (1, SPEAKER_REVISION, room, model, profiles, missing)


def _profile_reader(encode: Callable[[NDArray[np.float32]], list[tuple[int, int, Vector]]]) -> ProfileReader:
    # 缓存跟随模型会话释放，不持有旧模型或参考音频。
    @lru_cache(maxsize=16)
    def read(path: Path, identity: Stamp) -> tuple[Vector, ...]:
        blocks = encode(read_pcm(str(path)))
        check_cancellation()
        if stamp(path) != identity:
            raise ValueError("说话人参考文件在读取期间发生变化")
        if not blocks:
            raise ValueError("参考音频没有足够长的人声")
        return tuple(vector for _, _, vector in blocks)

    return read


@lru_cache(maxsize=1)
def _engine(root: Path, identity: Stamp, threads: int) -> tuple[ort.InferenceSession, ProfileReader]:
    verify_speakers(root)
    model, _ = create_governed_onnx_session(root / _MODEL, preferred_device="cpu", explicit_threads=threads)
    if stamp(root / _MODEL) != identity:
        raise ValueError("CAM++ 在加载期间发生变化")
    return model, _profile_reader(partial(_voices, model))


def _resources(root: Path, room: int | None) -> tuple[ort.InferenceSession, list[tuple[str, Vector]]]:
    while not _RESOURCE_LOCK.acquire(timeout=0.2):
        check_cancellation(force=False)
    try:
        check_cancellation()
        model, read = _engine(root, stamp(root / _MODEL), governed_onnx_threads(max_threads=2))
        refs = []
        for role, ref in _references(room):
            check_cancellation(force=False)
            refs.extend((role, vector) for vector in read(ref, stamp(ref)))
        return model, refs
    finally:
        _RESOURCE_LOCK.release()


def _embedding(model: ort.InferenceSession, samples: NDArray[np.float32]) -> Vector:
    import torch
    from torchaudio.compliance.kaldi import fbank

    check_cancellation(force=False)
    features = fbank(
        torch.from_numpy(samples.copy()).unsqueeze(0),
        sample_frequency=_RATE,
        num_mel_bins=80,
        dither=0.0,
        snip_edges=False,
    )
    features -= features.mean(dim=0)
    vector = model.run(["embedding"], {"x": features.unsqueeze(0).numpy()})[0].reshape(-1)
    norm = float(np.linalg.norm(vector))
    if vector.size != 192 or not np.isfinite(norm) or norm <= 1e-8:
        raise ValueError("CAM++ 输出无效")
    return {str(i): float(x) for i, x in enumerate(vector / norm)}


def _voices(model: ort.InferenceSession, audio: NDArray[np.float32]) -> list[tuple[int, int, Vector]]:
    check_cancellation()
    return [
        (start, end, _embedding(model, audio[start:end]))
        for start, end in speech_spans(audio, max_seconds=4.0, min_speech_ms=650)
        if end - start >= _RATE
    ]


class SpeakerClusters:
    """每次解码单独聚类，已知角色只接受明确提供的参考，匿名簇不跨段学习。"""

    def __init__(self, references: list[tuple[str, Vector]]) -> None:
        self.references = references
        self.guests: list[Vector] = []

    def identify(self, voice: Vector) -> str | None:
        """只有足够相似且没有其他近似角色时才标注身份。"""
        scores: dict[str, float] = {}
        for role, ref in self.references:
            scores[role] = max(scores.get(role, -1.0), fast_cosine_similarity(voice, ref))
        for i, ref in enumerate(self.guests, 1):
            scores[f"guest_{i}"] = fast_cosine_similarity(voice, ref)
        if scores:
            ranked = sorted(scores, key=scores.__getitem__, reverse=True)
            score = scores[ranked[0]]
            if score >= 0.55:
                if len(ranked) > 1 and score - scores[ranked[1]] < 0.08:
                    return None
                return ranked[0]
            if score >= 0.38:
                return None
        if len(self.guests) >= _MAX_GUESTS:
            return None
        self.guests.append(voice)
        return f"guest_{len(self.guests)}"


def supply_speakers(
    result: ASRTranscriptResult, path: str, audio: NormalizedAudioBuffer | None, room: int | None
) -> None:
    """只写入片内时间与固定角色，绝不持久化样音、参考路径或向量。"""
    root = speaker_directory()
    result.metadata.pop("speakers", None)
    if not root.is_dir():
        result.metadata["speaker_status"] = "missing"
        return
    if any(find_spec(name) is None for name in SPEAKER_DEPS):
        result.metadata["speaker_status"] = "dependencies"
        return
    from onnxruntime.capi.onnxruntime_pybind11_state import Fail, InvalidArgument, RuntimeException

    try:
        model, refs = _resources(root, room)
        clusters = SpeakerClusters(refs)
        turns = []
        for a, b, voice in _voices(model, audio.samples if audio is not None else read_pcm(path)):
            if label := clusters.identify(voice):
                turns.append({"speaker": label, "start": a / _RATE, "end": b / _RATE})
        result.metadata["speaker_status"] = "available" if turns else "unknown"
        if turns:
            result.metadata["speakers"] = turns
    except OperationCancelledError:
        raise
    except (
        OSError,
        ValueError,
        RuntimeError,
        ImportError,
        wave.Error,
        EOFError,
        Fail,
        InvalidArgument,
        RuntimeException,
    ) as exc:
        logger.warning("说话人区分不可用，保留转写，异常类型 {}", type(exc).__name__)
        result.metadata["speaker_status"] = "unavailable"
