# ruff: noqa: D100
from __future__ import annotations

import io
import math
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from loguru import logger

from app.accelerators import dispatcher
from app.analysis.transcription.audio_normalization import decode_asr_audio_in_memory
from app.analysis.transcription.models import ASRTranscriptResult, Word
from app.analysis.transcription.onnx_runtime import create_governed_onnx_session, governed_onnx_threads
from app.core.cancellation import OperationCancelledError, check_cancellation
from app.models.optional_assets import (
    CTC_ALGORITHM,
    CTC_REVISION,
    AlignmentIdentity,
    Stamp,
    alignment_identity,
    ctc_directory,
    stamp,
    verify_ctc,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    import onnxruntime as ort
    from numpy.typing import NDArray
    from sentencepiece import SentencePieceProcessor

    from app.analysis.transcription.audio_normalization import NormalizedAudioBuffer

_LOCK = threading.Lock()
_FRAME_RATE = 25
_STRIDE = 1 / _FRAME_RATE
_MAX_FRAMES = 45_000
_MAX_CACHED_BYTES = 64 * 1024 * 1024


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
    duration: float | None = None
    parts: tuple[str, ...] = ()
    starts: tuple[float, ...] = ()
    ends: tuple[float, ...] = ()

    @property
    def words(self) -> tuple[Word, ...]:
        """仅转写接口需要创建 Word，人工改字和渲染直接读取时间列。"""
        return tuple(Word(w, s, e) for w, s, e in zip(self.parts, self.starts, self.ends, strict=True))

    def evidence(self) -> dict[str, str | int]:
        """供断点、转写历史和界面使用，不写入声学特征。"""
        return {"status": self.status, "revision": CTC_REVISION, "algorithm": CTC_ALGORITHM, "frame_ms": 40}

    def rows(self) -> list[dict[str, str | float]]:
        """返回存储与字幕提取共用的源片段相对秒数。"""
        return [{"w": w, "start": s, "end": e} for w, s, e in zip(self.parts, self.starts, self.ends, strict=True)]

    def subtitle_rows(self, duration: float) -> list[dict[str, str | float]] | None:
        """仅允许渲染时裁去容器尾差，不能截掉整个词。"""
        if not self.ends or not math.isfinite(duration) or self.ends[-1] > duration + 0.5:
            return None
        if self.starts[-1] >= duration:
            return None
        rows = self.rows()
        rows[-1]["end"] = min(duration, self.ends[-1])
        return rows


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


def _labels(text: str, encode: Callable[[str], list[int]]) -> tuple[list[int], list[str], list[int]]:
    """分列记录词与标签右边界，避免为每个字分配临时容器。"""
    tokens: list[int] = []
    parts: list[str] = []
    ends: list[int] = []
    cached: dict[str, list[int]] = {}
    group_start = 0
    previous_ascii = False
    for index, char in enumerate(text):
        category = unicodedata.category(char)
        if (
            char.isspace()
            or category[0] in "PS"
            or category == "Cf"
            or "\ufe00" <= char <= "\ufe0f"
            or "\U000e0100" <= char <= "\U000e01ef"
            or char == "\u20e3"
        ):
            previous_ascii = False
            continue
        # 只改变编码器输入，字幕仍从原文按原位置切分。
        if char == "〇":
            char = "零"
        elif "\uff01" <= char <= "\uff5e" and char.isalnum():
            char = unicodedata.normalize("NFKC", char)
        if not ("\u3400" <= char <= "\u9fff" or char.isascii() and char.isalnum()):
            return [], [], []
        if char not in cached:
            cached[char] = encode("".join(_bbpe(b) for b in char.upper().encode()))
        ids = cached[char]
        if not ids or min(ids) <= 2:
            return [], [], []
        # 相邻拉丁字母与数字保留为一个词，避免字幕层在每个字符之间补空格。
        if tokens and not (previous_ascii and char.isascii()):
            parts.append(text[group_start:index])
            ends.append(len(tokens))
            group_start = index
        tokens.extend(ids)
        previous_ascii = char.isascii()
    if tokens:
        parts.append(text[group_start:])
        ends.append(len(tokens))
    return tokens, parts, ends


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
    if min(confidence) < math.log(0.01) or sum(confidence) / count < math.log(0.15):
        return []
    return [(s, e) for s, e in spans]


def align_scores(
    text: str, scores: NDArray[np.float32], duration: float, encode: Callable[[str], list[int]]
) -> Alignment:
    """根据实际发射帧合并同一字的子词，保留原文标点和空白。"""
    if scores.ndim != 2 or not 4 <= scores.shape[1] <= 4096:
        raise ValueError("CTC 发射矩阵无效")
    if not 0 < duration <= _MAX_FRAMES * _STRIDE or len(scores) > _MAX_FRAMES or len(text) > _MAX_FRAMES * 2:
        return Alignment("limit")
    tokens, parts, ends = _labels(text, encode)
    if not tokens:
        return Alignment("unsupported")
    # 外部矩阵也要验证不可达列，分块检查避免分配与整段等大的布尔矩阵。
    if any(not np.isfinite(scores[i : i + 256]).all() for i in range(0, len(scores), 256)):
        raise ValueError("CTC 发射矩阵无效")
    return _align_tokens(tokens, parts, ends, scores, duration)


def _align_tokens(
    tokens: list[int], parts: list[str], ends: list[int], scores: NDArray[np.float32], duration: float
) -> Alignment:
    if max(tokens) >= scores.shape[1]:
        raise ValueError("CTC 标签超出词表范围")
    if dispatcher.get_backend() == "Rust":
        # 只读视图可能仍有可写别名。释放 GIL 前必须追溯到不可变的实际存储。
        raw = scores.base
        while isinstance(raw, np.ndarray):
            raw = raw.base
        native = dispatcher.require_native_backend()
        if isinstance(raw, bytes) and scores.flags.c_contiguous and scores.dtype == np.float32 and scores.size:
            spans = native.ctc_path(raw, scores.shape[1], tokens, scores)
        else:
            raw = np.ascontiguousarray(scores, dtype=np.float32).tobytes()
            spans = native.ctc_path(raw, scores.shape[1], tokens)
    else:
        spans = [frame for pair in _ctc_path(scores, tokens) for frame in pair]
    if not spans:
        return Alignment("unmatched")
    # 每帧 40 毫秒。直接除以整数帧率，避免长片逐字舍入带来的开销。
    starts = tuple(spans[2 * i] / _FRAME_RATE for i in [0, *ends[:-1]])
    stops = tuple(min(duration, spans[2 * j - 1] / _FRAME_RATE) for j in ends)
    if any(s >= e for s, e in zip(starts, stops, strict=True)):
        return Alignment("unmatched")
    return Alignment("aligned", duration, tuple(parts), starts, stops)


@lru_cache(maxsize=1)
def _engine(identity: AlignmentIdentity, threads: int) -> tuple[ort.InferenceSession, SentencePieceProcessor]:
    from sentencepiece import SentencePieceProcessor

    root = Path(identity.directory)
    verify_ctc(root)
    model, _ = create_governed_onnx_session(root / "model.int8.onnx", preferred_device="cpu", explicit_threads=threads)
    tokenizer = SentencePieceProcessor(model_proto=(root / "bbpe.model").read_bytes())
    if identity != alignment_identity():
        raise ValueError("CTC 模型在加载期间发生变化")
    return model, tokenizer


def _emissions(model: ort.InferenceSession, audio: NormalizedAudioBuffer) -> NDArray[np.float32]:
    length = math.ceil(audio.evidence.duration_s / _STRIDE)
    return _collect_scores(_emission_blocks(model, audio, length), length)


def _collect_scores(blocks: Iterable[NDArray[np.float32]], length: int) -> NDArray[np.float32]:
    # 按块写入，结束后让 NumPy 和 Rust 共享不可变缓冲区，避免再对整段矩阵调用 tobytes。
    with io.BytesIO() as buffer:
        for block in blocks:
            if block.ndim != 2 or block.shape[1] != 1000 or not np.isfinite(block).all():
                raise ValueError("CTC 发射矩阵无效")
            buffer.write(np.ascontiguousarray(block, dtype=np.float32))
        raw = buffer.getvalue()
    if len(raw) != length * 1000 * np.dtype(np.float32).itemsize:
        raise ValueError("CTC 发射矩阵帧数不符")
    return np.ndarray((length, 1000), dtype=np.float32, buffer=raw)


def _emission_blocks(
    model: ort.InferenceSession, audio: NormalizedAudioBuffer, length: int
) -> Iterator[NDArray[np.float32]]:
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
            yield logits[0, : min(16, length - offset)]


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
    identity = alignment_identity()
    if identity.missing:
        return Alignment("dependencies")
    from onnxruntime.capi.onnxruntime_pybind11_state import Fail, InvalidArgument, RuntimeException

    try:
        with _exclusive():
            check_cancellation()
            if len(text) > _MAX_FRAMES * 2:
                return Alignment("limit")
            model, tokenizer = _engine(alignment_identity(), governed_onnx_threads(max_threads=2))
            tokens, parts, ends = _labels(text, tokenizer.encode)
            if not tokens:
                return Alignment("unsupported")
            if len(tokens) > _MAX_FRAMES:
                return Alignment("limit")
            if audio is None:
                scores, duration = _file_scores(path, stamp(path), model)
                # 当前调用仍持有矩阵，超出预算的长录音在调用结束后即可回收。
                if scores.nbytes > _MAX_CACHED_BYTES:
                    _file_scores.cache_clear()
            else:
                duration = audio.evidence.duration_s
                if not 0 < duration <= _MAX_FRAMES * _STRIDE:
                    return Alignment("limit")
                scores = _emissions(model, audio)
            aligned = _align_tokens(tokens, parts, ends, scores, duration)
            check_cancellation()
            return aligned
    except OperationCancelledError:
        raise
    except _DurationLimit:
        return Alignment("limit")
    except (OSError, ValueError, RuntimeError, Fail, InvalidArgument, RuntimeException) as exc:
        logger.warning("可选中文 CTC 对齐不可用，保留正文及原有精度，异常类型 {}", type(exc).__name__)
        return Alignment("unavailable")


def alignment_text(result: ASRTranscriptResult, aliases: dict[str, str] | None, *, window: bool) -> str:
    """按入库顺序生成对齐目标，保留原始识别结果供词表使用记录核对。"""
    from app.analysis.room_config import apply_aliases

    text = apply_aliases(result.final_text or result.text, aliases or {})
    return text.strip() if window else text


def supply_words(
    result: ASRTranscriptResult,
    path: Path,
    audio: NormalizedAudioBuffer | None,
    *,
    aliases: dict[str, str] | None = None,
    window: bool = False,
) -> None:
    """仅补齐缺失的词时间，不改写模型正文、句级证据或已有词。"""
    if result.result_type != "speech" or any(segment.words for segment in result.segments):
        return
    text = alignment_text(result, aliases, window=window)
    aligned = align_text(text, path, audio)
    result.metadata["forced_alignment"] = aligned.evidence()
    if aligned.parts and aligned.duration:
        result.aligned_words = list(aligned.words)
