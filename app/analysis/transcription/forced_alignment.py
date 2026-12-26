# ruff: noqa: D100
from __future__ import annotations

import math
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from loguru import logger

from app.analysis.transcription.audio_normalization import decode_asr_audio_in_memory
from app.analysis.transcription.models import ASRTranscriptResult, Word
from app.analysis.transcription.onnx_runtime import create_governed_onnx_session, governed_onnx_threads
from app.core.cancellation import OperationCancelledError, check_cancellation
from app.models.optional_assets import (
    CTC_DEPS,
    CTC_REVISION,
    Stamp,
    alignment_identity,
    ctc_directory,
    stamp,
    verify_ctc,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import onnxruntime as ort
    from numpy.typing import NDArray
    from sentencepiece import SentencePieceProcessor

    from app.analysis.transcription.audio_normalization import NormalizedAudioBuffer

_LOCK = threading.Lock()
_STRIDE = 0.04
_MAX_FRAMES = 45_000


class _DurationLimit(ValueError):
    """输入片段超过单次处理上限。"""


@contextmanager
def _exclusive() -> Iterator[None]:
    while not _LOCK.acquire(timeout=0.2):
        check_cancellation(force=False)
    try:
        yield
    finally:
        _LOCK.release()


@dataclass(frozen=True, slots=True)
class Alignment:
    """仅完整路径包含词时间。失败状态保留明确原因，原文不变。"""

    status: str
    words: tuple[Word, ...] = ()
    duration: float | None = None

    def evidence(self) -> dict[str, str | int]:
        """供断点、转写历史和界面使用，不写入声学特征。"""
        return {"status": self.status, "revision": CTC_REVISION, "frame_ms": 40}

    def rows(self) -> list[dict[str, str | float]]:
        """返回存储与字幕提取共用的源片段相对秒数。"""
        return [{"w": w.word, "start": w.start, "end": w.end} for w in self.words]


def alignment_label(value: object) -> str | None:
    """只展示本地已知的状态，不展示模型路径或底层异常。"""
    if not isinstance(value, dict):
        return None
    return {
        "aligned": "已按声音定位到字",
        "missing": "未安装中文 CTC 辅助包",
        "dependencies": "缺少 CTC 运行依赖",
        "unsupported": "文字超出模型支持范围",
        "unmatched": "声音与文字无法可靠匹配",
        "unavailable": "音频或模型不可用",
        "limit": "原片或正文超过对齐上限",
        "changed": "正文变化，原时间不适用",
    }.get(str(value.get("status")))


def _bbpe(byte: int) -> str:
    # sherpa-onnx BBPE 采用可打印码点，并跳过四组保留码点。
    if byte < 127:
        return chr(byte)
    return chr(
        byte + (161 if byte <= 144 else 163 if byte <= 155 else 165 if byte <= 163 else 166 if byte <= 216 else 167)
    )


def _labels(text: str, encode: Callable[[str], list[int]]) -> tuple[list[int], list[tuple[str, int, int]]]:
    tokens: list[int] = []
    groups: list[tuple[str, int, int]] = []
    prefix = ""
    for char in text:
        if char.isspace() or unicodedata.category(char).startswith("P"):
            if groups:
                value, start, end = groups[-1]
                groups[-1] = (value + char, start, end)
            else:
                prefix += char
            continue
        if not ("\u3400" <= char <= "\u9fff" or char.isascii() and char.isalnum()):
            return [], []
        ids = encode("".join(_bbpe(b) for b in char.upper().encode()))
        if not ids or min(ids) <= 2:
            return [], []
        groups.append((prefix + char, len(tokens), len(tokens) + len(ids) - 1))
        tokens.extend(ids)
        prefix = ""
    return tokens, groups


def _ctc_path(scores: NDArray[np.float32], tokens: list[int]) -> list[tuple[int, int]]:
    """按 CTC 空白、停留和跨符号约束求最大似然路径，分块保存可达前驱。"""
    count = len(tokens)
    if not count or len(scores) < count + sum(a == b for a, b in zip(tokens, tokens[1:], strict=False)):
        return []
    labels = np.zeros(2 * count + 1, dtype=np.int32)
    labels[1::2] = tokens
    jump = np.zeros(len(labels), dtype=bool)
    jump[2:] = (labels[2:] != 0) & (labels[2:] != labels[:-2])
    previous = np.full(len(labels) + 2, -np.inf, dtype=np.float32)
    previous[2] = 0
    # 只保留当前可达区间，语音和文本严重不符时尽早拒绝。
    trace: list[tuple[int, NDArray[np.int8]]] = []
    left, right = 0, 1
    for t, frame in enumerate(scores):
        if t % 64 == 0:
            check_cancellation(force=False)
        right = min(len(labels), right + 2)
        if right - left > 4096:
            return []
        window = previous[left : right + 2]
        paths = np.stack((window[2:], window[1:-1], np.where(jump[left:right], window[:-2], -np.inf)))
        move = paths.argmax(axis=0).astype(np.int8)
        trace.append((left, move))
        values = paths.max(axis=0) + frame[labels[left:right]]
        peak = values.max()
        if not np.isfinite(peak):
            return []
        values -= peak
        values[values < -40] = -np.inf
        valid = np.flatnonzero(np.isfinite(values))
        previous[left + 2 : right + 2] = values
        right = left + int(valid[-1]) + 1
        left += int(valid[0])
        previous[left : left + 2] = -np.inf
    state = len(labels) - 2 + int(previous[-1] > previous[-2])
    if state < left or state >= right or not math.isfinite(previous[state + 2]):
        return []
    spans = [[len(scores), 0] for _ in tokens]
    for t in range(len(trace) - 1, -1, -1):
        start, move = trace[t]
        if state % 2:
            span = spans[state // 2]
            span[0], span[1] = t, max(t + 1, span[1])
        state -= int(move[state - start])
    confidence = [float(scores[s:e, label].max()) for (s, e), label in zip(spans, tokens, strict=True)]
    if min(confidence) < math.log(0.001) or sum(confidence) / count < math.log(0.15):
        return []
    return [(s, e) for s, e in spans]


def align_scores(
    text: str, scores: NDArray[np.float32], duration: float, encode: Callable[[str], list[int]]
) -> Alignment:
    """根据实际发射帧合并同一字的子词，保留原文标点和空白。"""
    if not 0 < duration <= _MAX_FRAMES * _STRIDE or len(scores) > _MAX_FRAMES or len(text) > _MAX_FRAMES * 2:
        return Alignment("limit")
    tokens, groups = _labels(text, encode)
    if not tokens:
        return Alignment("unsupported")
    if scores.ndim != 2 or max(tokens) >= scores.shape[1] or not np.isfinite(scores).all():
        raise ValueError("CTC 发射矩阵无效")
    spans = _ctc_path(scores, tokens)
    if not spans:
        return Alignment("unmatched")
    words = tuple(
        Word(char, round(spans[i][0] * _STRIDE, 3), min(duration, round(spans[j][1] * _STRIDE, 3)))
        for char, i, j in groups
    )
    if any(w.start >= w.end for w in words):
        return Alignment("unmatched")
    return Alignment("aligned", words, duration)


@lru_cache(maxsize=1)
def _engine(
    identity: tuple[str, str, tuple[Stamp, ...]], threads: int
) -> tuple[ort.InferenceSession, SentencePieceProcessor]:
    from sentencepiece import SentencePieceProcessor

    root = Path(identity[1])
    verify_ctc(root)
    model, _ = create_governed_onnx_session(root / "model.int8.onnx", preferred_device="cpu", explicit_threads=threads)
    tokenizer = SentencePieceProcessor(model_proto=(root / "bbpe.model").read_bytes())
    if identity != alignment_identity():
        raise ValueError("CTC 模型在加载期间发生变化")
    return model, tokenizer


def _emissions(model: ort.InferenceSession, audio: NormalizedAudioBuffer) -> NDArray[np.float32]:
    import torch
    from torchaudio.compliance.kaldi import fbank

    if audio.evidence.sample_rate != 16000 or len(audio.samples) < 400:
        raise ValueError("CTC 需要 16 kHz 有效音频")
    inputs = model.get_inputs()
    names = [i.name for i in inputs]
    states = [
        np.zeros(
            [n if isinstance(n, int) else 1 for n in i.shape],
            dtype=np.int64 if i.type == "tensor(int64)" else np.float32,
        )
        for i in inputs[1:]
    ]
    length = math.ceil(audio.evidence.duration_s / _STRIDE)
    scores = np.empty((length, 1000), dtype=np.float32)
    # 每次送入 64 帧及 13 帧右上下文。特征窗口额外携带左右样本，避免在块边界做镜像补齐。
    for base in range(0, length, 256):
        check_cancellation(force=False)
        left = max(0, base * 4 - 3)
        block = audio.samples[left * 160 : (base * 4 + 1024 + 16) * 160]
        features = fbank(
            torch.from_numpy(block.copy()).unsqueeze(0),
            num_mel_bins=80,
            sample_frequency=16000.0,
            high_freq=-400,
            snip_edges=False,
            dither=0,
        ).numpy()
        features = np.pad(features[base * 4 - left :], ((0, 77), (0, 0)), constant_values=math.log(1e-10))
        for offset in range(base, min(length, base + 256), 16):
            check_cancellation(force=False)
            start = (offset - base) * 4
            batch = features[None, start : start + 77]
            logits, *states = model.run(None, dict(zip(names, [batch, *states], strict=True)))
            scores[offset : offset + 16] = logits[0, : min(16, length - offset)]
    return scores


@lru_cache(maxsize=1)
def _file_scores(path: Path, identity: Stamp, model: ort.InferenceSession) -> tuple[NDArray[np.float32], float]:
    limit = _MAX_FRAMES * _STRIDE
    # 标准化 WAV 可直接读取。压缩输入多解码一帧用于判定超长，防止按截断音频生成整段时间。
    bounded = path.suffix.lower() not in {".wav", ".wave"} or identity[2] > 32000 * limit
    audio = decode_asr_audio_in_memory(
        str(path), end_s=limit + _STRIDE if bounded else None, check_cancelled=check_cancellation
    )
    if audio.evidence.duration_s > _MAX_FRAMES * _STRIDE:
        raise _DurationLimit("CTC 单段音频超过时长上限")
    scores = _emissions(model, audio)
    if stamp(path) != identity:
        raise ValueError("原片在对齐期间发生变化")
    return scores, audio.evidence.duration_s


def align_text(text: str, path: Path, audio: NormalizedAudioBuffer | None = None) -> Alignment:
    """仅使用本地核验模型；缺少可选资源或无法匹配时保留正文和原有精度。"""
    if not ctc_directory().is_dir():
        return Alignment("missing")
    if not all(find_spec(name) for name in CTC_DEPS):
        return Alignment("dependencies")
    from onnxruntime.capi.onnxruntime_pybind11_state import Fail, InvalidArgument, RuntimeException

    try:
        with _exclusive():
            check_cancellation()
            model, tokenizer = _engine(alignment_identity(), governed_onnx_threads(max_threads=2))
            if audio is None:
                scores, duration = _file_scores(path, stamp(path), model)
            else:
                duration = audio.evidence.duration_s
                if not 0 < duration <= _MAX_FRAMES * _STRIDE:
                    return Alignment("limit")
                scores = _emissions(model, audio)
            aligned = align_scores(text, scores, duration, tokenizer.encode)
            check_cancellation()
            return aligned
    except OperationCancelledError:
        raise
    except _DurationLimit:
        return Alignment("limit")
    except (OSError, ValueError, RuntimeError, Fail, InvalidArgument, RuntimeException) as exc:
        logger.warning("可选中文 CTC 对齐不可用，保留正文及原有精度，异常类型 {}", type(exc).__name__)
        return Alignment("unavailable")


def supply_words(result: ASRTranscriptResult, path: Path, audio: NormalizedAudioBuffer | None) -> None:
    """仅补齐缺失的词时间，不改写模型正文、句级证据或已有词。"""
    if result.result_type != "speech" or any(segment.words for segment in result.segments):
        return
    text = result.final_text or result.text
    aligned = align_text(text, path, audio)
    result.metadata["forced_alignment"] = aligned.evidence()
    if aligned.words and aligned.duration:
        result.aligned_words = list(aligned.words)
