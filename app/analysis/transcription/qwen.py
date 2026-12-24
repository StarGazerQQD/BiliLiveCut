# ruff: noqa: D100
from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from app.analysis.asr_metrics import measure_time
from app.analysis.model_pool import model_pool
from app.analysis.transcription.local_audio import batch_memory_guard, transcribe_local_audio
from app.analysis.transcription.models import ASRSegmentResult, ASRTranscriptResult
from app.core.asr_devices import require_torch_device
from app.core.config import settings

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray
    from transformers import PreTrainedModel, ProcessorMixin

    from app.analysis.transcription.audio_normalization import NormalizedAudioBuffer


class QwenASRBackend:
    """通过原生 Transformers 在用户选择的设备上执行 Qwen3-ASR。"""

    model_id = "Qwen/Qwen3-ASR-0.6B-hf"
    revision = "7f1569a48a89f3e3f4dc3a5c9d28bddd903bc76c"

    def __init__(self) -> None:
        root = os.environ.get("BLC_MODELS_DIR")
        self.directory = Path(root) / "qwen3_asr" if root else None
        self.identity = f"{self.directory or self.model_id}@{self.revision}"

    def load(self) -> tuple[ProcessorMixin, PreTrainedModel]:
        """相同来源加载处理器与模型；便携版缺少选装文件时直接报告。"""
        if self.directory is not None and not self.directory.is_dir():
            raise FileNotFoundError(f"请先安装可选的 Qwen3-ASR-0.6B 模型：{self.directory}")
        device = settings.asr_primary_device
        require_torch_device(device, role="primary")
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor

        source = str(self.directory or self.model_id)
        options = {"local_files_only": True} if self.directory is not None else {"revision": self.revision}
        processor = AutoProcessor.from_pretrained(source, **options)
        dtype = torch.float32
        if torch.device(device).type == "cuda":
            with torch.cuda.device(device):
                dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        try:
            loaded_model = AutoModelForMultimodalLM.from_pretrained(
                source,
                dtype=dtype,
                attn_implementation="sdpa",
                **options,
            )
        except (TypeError, ValueError):
            loaded_model = AutoModelForMultimodalLM.from_pretrained(source, dtype=dtype, **options)
        model = loaded_model.to(device).eval()
        return processor, model

    def transcribe(
        self,
        audio_path: str,
        initial_prompt: str | None = None,
        *,
        memory_audio: NormalizedAudioBuffer | None = None,
    ) -> ASRTranscriptResult:
        """识别完整分段或已截取窗口，只报告引擎实际提供的语言与区间。"""
        import torch

        def _decode_one(
            processor: ProcessorMixin,
            model: PreTrainedModel,
            samples: NDArray[np.float32],
            start: float,
            end: float,
        ) -> ASRTranscriptResult:
            inputs = processor.apply_transcription_request(
                audio=samples, prompt=initial_prompt, language=None, return_tensors="pt"
            )
            inputs = inputs.to(model.device, model.dtype)
            with measure_time("qwen3_asr_generate"):
                output = model.generate(**inputs)
            generated = output[:, inputs["input_ids"].shape[1] :]
            eos = model.generation_config.eos_token_id
            end_ids = eos if isinstance(eos, list) else [eos]
            if generated.shape[1] and generated[0, -1].item() not in end_ids:
                raise RuntimeError("Qwen3-ASR 输出缺少结束标记，无法确认转写完整")
            parsed = processor.decode(generated, return_format="parsed")[0]
            text = parsed["transcription"].strip()
            language = parsed.get("language") or None
            segment = ASRSegmentResult(start, end, text, language=language)
            return ASRTranscriptResult(text=text, language=language, segments=[segment])

        def decode(samples: NDArray[np.float32], start: float, end: float) -> ASRTranscriptResult:
            with model_pool.use("primary", self.identity, self.load) as loaded, torch.inference_mode():
                processor, model = loaded
                return _decode_one(processor, model, samples, start, end)

        def decode_batch(
            batch_items: Sequence[tuple[NDArray[np.float32], float, float]],
        ) -> list[ASRTranscriptResult]:
            if len(batch_items) <= 1:
                return [decode(samples, s_t, e_t) for samples, s_t, e_t in batch_items]
            with model_pool.use("primary", self.identity, self.load) as loaded, torch.inference_mode():
                processor, model = loaded
                try:
                    inputs = processor.apply_transcription_request(
                        audio=[samples for samples, _s, _e in batch_items],
                        prompt=initial_prompt,
                        language=None,
                        return_tensors="pt",
                    )
                except (TypeError, ValueError):
                    return [_decode_one(processor, model, samples, s_t, e_t) for samples, s_t, e_t in batch_items]
                with batch_memory_guard():
                    inputs = inputs.to(model.device, model.dtype)
                prompt_width = inputs["input_ids"].shape[1]
                if inputs["input_ids"].shape[0] != len(batch_items):
                    return [_decode_one(processor, model, samples, s_t, e_t) for samples, s_t, e_t in batch_items]
                with batch_memory_guard(), measure_time("qwen3_asr_generate"):
                    output = model.generate(**inputs)
                generated = output[:, prompt_width:]
                eos = model.generation_config.eos_token_id
                end_ids = set(eos if isinstance(eos, list) else [eos])
                for row_idx in range(generated.shape[0]):
                    row_tokens = generated[row_idx]
                    if row_tokens.numel() and not any(tok in end_ids for tok in row_tokens.tolist()):
                        raise RuntimeError("Qwen3-ASR 输出缺少结束标记，无法确认转写完整")
                parsed_rows = processor.decode(generated, return_format="parsed")
                if not isinstance(parsed_rows, list) or len(parsed_rows) != len(batch_items):
                    return [_decode_one(processor, model, samples, s_t, e_t) for samples, s_t, e_t in batch_items]
                outputs: list[ASRTranscriptResult] = []
                for parsed, (_samples, s_t, e_t) in zip(parsed_rows, batch_items, strict=True):
                    text = parsed["transcription"].strip()
                    language = parsed.get("language") or None
                    segment = ASRSegmentResult(s_t, e_t, text, language=language)
                    outputs.append(ASRTranscriptResult(text=text, language=language, segments=[segment]))
                return outputs

        result = transcribe_local_audio(
            audio_path,
            backend="qwen3_asr",
            model_id=self.model_id,
            revision=self.revision,
            decode=decode,
            decode_batch=decode_batch,
            memory_audio=memory_audio,
        )
        if result.metadata["primary_invoked"]:
            result.model_source = "local" if self.directory else "online"
            result.loaded_from = str(self.directory or self.model_id)
            result.model_catalog_id = "qwen3_asr"
        return result
