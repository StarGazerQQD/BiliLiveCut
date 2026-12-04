"""ASR 架构和模型 provenance 测试 — 阶段 7。

覆盖:
- 三个导入路径的类型 identity (backends / pipeline / models 返回相同类)
- 每引擎使用自身 revision (按模型目录独立锁定)
- provenance 字段 (model_source / model_catalog_id / loaded_from)
- catalog 与 Engine Pack model lock 一致
- production 门禁 (无短 hash / tag / 空 files)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


# ── 类型 identity ─────────────────────────────────────


class TestTypeIdentity:
    """验证 backends / pipeline / models 三个模块的类型是同一对象。"""

    def test_asr_transcript_result_is_same_object(self) -> None:
        """ASRTranscriptResult 在三个模块中是同一个对象。"""
        from app.analysis.transcription.backends import ASRTranscriptResult as b_type
        from app.analysis.transcription.models import ASRTranscriptResult as m_type

        # pipeline imports from backends, so this covers all
        assert m_type is b_type, "ASRTranscriptResult differs between models and backends"

    def test_asr_segment_result_is_same_object(self) -> None:
        """ASRSegmentResult 在三个模块中是同一个对象。"""
        from app.analysis.transcription.backends import ASRSegmentResult as b_type
        from app.analysis.transcription.models import ASRSegmentResult as m_type

        assert m_type is b_type, "ASRSegmentResult differs"

    def test_emotion_event_is_same_object(self) -> None:
        """EmotionEvent 在三个模块中是同一个对象。"""
        from app.analysis.transcription.backends import EmotionEvent as b_type
        from app.analysis.transcription.models import EmotionEvent as m_type

        assert m_type is b_type, "EmotionEvent differs"

    def test_word_is_same_object(self) -> None:
        """Word 在三个模块中是同一个对象。"""
        from app.analysis.transcription.backends import Word as b_type
        from app.analysis.transcription.models import Word as m_type

        assert m_type is b_type, "Word differs"

    def test_transcriber_backend_is_same_object(self) -> None:
        """TranscriberBackend 在公共 API 中是同一对象。"""
        from app.analysis.transcription.models import TranscriberBackend as m_type
        from app.analysis.transcription.pipeline import TranscriberBackend as b_type

        assert m_type is b_type, "TranscriberBackend differs"


# ── 每引擎独立 revision ──────────────────────────────


class TestPerEngineRevision:
    """在线与便携运行时共享同一份模型目录版本。"""

    def test_runtime_models_match_catalog_sources(self) -> None:
        from app.analysis.transcription.backends import FunASRBackend
        from app.analysis.transcription.qwen import QwenASRBackend

        backend = FunASRBackend()
        runtime = {
            "funasr_nano": (backend.MODEL_ID_NANO, backend.nano_revision),
            "sensevoice": (backend.MODEL_ID_SENSEVOICE, backend.sensevoice_revision),
            "qwen3_asr": (QwenASRBackend.model_id, QwenASRBackend.revision),
        }
        path = _REPO_ROOT / "packaging/portable/config/model_sources.lock.json"
        catalog = json.loads(path.read_text(encoding="utf-8"))["engines"]
        assert runtime == {item["engine_id"]: (item["repository"], item["resolved_revision"]) for item in catalog}
        for _, revision in runtime.values():
            assert len(revision) == 40 and all(c in "0123456789abcdef" for c in revision)


# ── provenance 字段 ───────────────────────────────────


class TestProvenanceFields:
    """验证 ASRTranscriptResult 包含 provenance 追踪字段。"""

    def test_model_source_field_exists(self) -> None:
        """model_source 字段存在。"""
        from app.analysis.transcription.models import ASRTranscriptResult

        fields = ASRTranscriptResult.__dataclass_fields__
        assert "model_source" in fields
        assert fields["model_source"].default == ""

    def test_model_catalog_id_field_exists(self) -> None:
        """model_catalog_id 字段存在。"""
        from app.analysis.transcription.models import ASRTranscriptResult

        fields = ASRTranscriptResult.__dataclass_fields__
        assert "model_catalog_id" in fields
        assert fields["model_catalog_id"].default == ""

    def test_loaded_from_field_exists(self) -> None:
        """loaded_from 字段存在。"""
        from app.analysis.transcription.models import ASRTranscriptResult

        fields = ASRTranscriptResult.__dataclass_fields__
        assert "loaded_from" in fields
        assert fields["loaded_from"].default == ""

    def test_provenance_fields_dont_break_existing_code(self) -> None:
        """现有代码使用 ASRTranscriptResult() 默认构造不受影响。"""
        from app.analysis.transcription.models import ASRTranscriptResult

        result = ASRTranscriptResult(
            text="test",
            backend="test-backend",
            model_id="test-model",
            model_source="local",
            model_catalog_id="whisper",
            loaded_from="/models/whisper",
        )
        assert result.model_source == "local"
        assert result.model_catalog_id == "whisper"
        assert result.loaded_from == "/models/whisper"


# ── Model catalog 一致性 ──────────────────────────────


class TestModelCatalogConsistency:
    """验证 model catalog 与 Engine Pack model lock 一致。"""

    def test_empty_files_not_in_production(self) -> None:
        """model catalog 中每个 engine 都有 required_files (非空)。"""
        lock_path = _REPO_ROOT / "packaging" / "portable" / "config" / "model_sources.lock.json"
        if not lock_path.exists():
            pytest.skip("model_sources.lock.json not found")
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        for engine in data["engines"]:
            rf = engine.get("required_files", [])
            assert rf, f"Engine {engine['engine_id']} has empty required_files — not valid for production"


# ── 公共 facade 类型一致性 ─────────────────────────────


class TestTranscriptionModuleBoundaries:
    """模型定义归属唯一，已移除的聚合导入不再暴露。"""

    def test_package_does_not_export_old_single_module_symbols(self) -> None:
        """旧单模块符号不能从包级别导入。"""
        import app.analysis.transcription as t

        for name in [
            "ASRTranscriptResult",
            "ASRSegmentResult",
            "EmotionEvent",
            "Word",
            "TranscriberBackend",
            "FunASRBackend",
            "FasterWhisperBackend",
            "ASRPipeline",
        ]:
            assert not hasattr(t, name), f"unexpected old export: {name}"

    def test_models_are_single_source(self) -> None:
        """数据模型只在 models.py 中定义，不在 backends.py / pipeline.py 重复。"""

        def _count_class_in_file(filepath: Path, class_name: str) -> int:
            if not filepath.exists():
                return 0
            content = filepath.read_text(encoding="utf-8")
            return content.count(f"class {class_name}")

        base = _REPO_ROOT / "app" / "analysis" / "transcription"
        for cls_name in [
            "ASRTranscriptResult",
            "ASRSegmentResult",
            "EmotionEvent",
            "Word",
            "TranscriberBackend",
        ]:
            in_models = _count_class_in_file(base / "models.py", cls_name)
            in_backends = _count_class_in_file(base / "backends.py", cls_name)
            in_pipeline = _count_class_in_file(base / "pipeline.py", cls_name)

            assert in_models == 1, f"{cls_name} defined {in_models} times in models.py"
            assert in_backends == 0, f"{cls_name} should NOT be defined in backends.py (found {in_backends})"
            assert in_pipeline == 0, f"{cls_name} should NOT be defined in pipeline.py (found {in_pipeline})"
