"""模型等价性测试 — 在线/离线 Catalog、Builder/Downloader 布局一致性。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pytest import MonkeyPatch

_portable_dir = Path(__file__).resolve().parent.parent  # portable/
import sys

if str(_portable_dir / "src") not in sys.path:
    sys.path.insert(0, str(_portable_dir / "src"))
if str(_portable_dir / "config") not in sys.path:
    sys.path.insert(0, str(_portable_dir / "config"))


def _load_lock() -> dict:
    path = _portable_dir / "config" / "model_sources.lock.json"
    if not path.exists():
        pytest.skip("model_sources.lock.json not found")
    return json.loads(path.read_text(encoding="utf-8"))


class TestModelCatalogSingleSource:
    def test_all_engines_have_resolved_revision(self) -> None:
        catalog = _load_lock()
        for engine in catalog["engines"]:
            rev = engine.get("resolved_revision", "")
            assert rev, f"Engine {engine['engine_id']}: resolved_revision empty"
            assert rev not in ("main", "master"), f"Engine {engine['engine_id']}: floating revision {rev}"
            if engine["hub"] == "huggingface" or not rev.startswith("v"):
                assert len(rev) == 40 and all(char in "0123456789abcdef" for char in rev), (
                    f"Engine {engine['engine_id']}: revision must be a full commit or version tag: {rev}"
                )

    def test_master_only_modelscope_repositories_use_resolved_commits(self) -> None:
        catalog = _load_lock()
        expected = {
            "sensevoice": "7bf452403abd7353a300cd760f7adae7701c92c1",
            "funasr_nano": "05201c46f1c38592b1567f857c0d56eab3d0d8ef",
        }
        actual = {engine["engine_id"]: engine["resolved_revision"] for engine in catalog["engines"]}
        assert {engine_id: actual[engine_id] for engine_id in expected} == expected

    def test_no_legacy_funasr_repo(self) -> None:
        catalog = _load_lock()
        funasr = next(e for e in catalog["engines"] if e["engine_id"] == "funasr_nano")
        assert "FunAudioLLM/Fun-ASR-Nano-2512" in funasr["repository"], f"Wrong funasr repo: {funasr['repository']}"

    def test_locked_sources_include_qwen_and_nano_component(self) -> None:
        engines = {e["engine_id"]: e for e in _load_lock()["engines"]}
        assert set(engines) == {"funasr_nano", "sensevoice", "qwen3_asr"}
        qwen = engines["qwen3_asr"]
        assert qwen["repository"] == "Qwen/Qwen3-ASR-0.6B-hf"
        assert set(qwen["files"]) == set(qwen["required_files"])
        assert len(qwen["files"]["model.safetensors"]["sha256"]) == 64
        components = engines["funasr_nano"]["third_party_components"]
        assert [component["target_subdir"] for component in components] == ["Qwen3-0.6B"]

    def test_all_submodels_have_explicit_target_subdir(self) -> None:
        catalog = _load_lock()
        for engine in catalog["engines"]:
            for sub in engine.get("sub_models", []):
                assert sub.get("target_subdir"), f"{engine['engine_id']} sub-model missing target_subdir"

    def test_no_duplicate_engine_ids(self) -> None:
        catalog = _load_lock()
        ids = [e["engine_id"] for e in catalog["engines"]]
        assert len(ids) == len(set(ids)), f"Duplicate IDs: {ids}"

    def test_no_duplicate_target_paths(self) -> None:
        catalog = _load_lock()
        paths = [e["target_path"] for e in catalog["engines"]]
        assert len(paths) == len(set(paths)), f"Duplicate paths: {paths}"

    def test_downloader_uses_catalog(self) -> None:
        downloader_py = _portable_dir / "src" / "blc_portable" / "engine_pack" / "downloader.py"
        content = downloader_py.read_text(encoding="utf-8")
        assert "_load_engine_defs" in content, "downloader.py does not use catalog loader"
        assert "ENGINES: list" not in content, "downloader.py still has independent ENGINES list"

    def test_all_distributed_components_have_verified_license_evidence(self) -> None:
        catalog = _load_lock()
        required = {"name", "spdx", "source", "evidence_url", "license_file", "verified_at"}
        for engine in catalog["engines"]:
            components = [engine, *engine.get("sub_models", []), *engine.get("third_party_components", [])]
            for component in components:
                license_info = component.get("license", {})
                assert required <= license_info.keys(), f"Incomplete license metadata: {component}"
                assert license_info["redistribution_verified"] is True
                license_path = _portable_dir / license_info["license_file"]
                assert license_path.is_file(), f"Missing license file: {license_path}"

    def test_production_redistribution_gate_passes(self) -> None:
        from blc_portable.engine_pack.builder import validate_redistribution_readiness

        assert validate_redistribution_readiness() == []

    def test_license_materials_are_copied_into_pack(self, tmp_path: Path) -> None:
        from blc_portable.engine_pack.builder import copy_license_materials

        copy_license_materials(tmp_path)
        assert (tmp_path / "licenses" / "THIRD_PARTY_NOTICES.md").is_file()
        assert (tmp_path / "licenses" / "MIT.txt").is_file()
        assert (tmp_path / "licenses" / "Apache-2.0.txt").is_file()

    def test_prepared_models_accept_current_locked_layout(self, tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
        from blc_portable.engine_pack import builder

        engines = builder._get_engines_for_build()
        locked = {"size": 7, "sha256": hashlib.sha256(b"fixture").hexdigest()}
        for engine in engines:
            engine["files"] = {name: dict(locked) for name in engine["files"]}
        monkeypatch.setattr(builder, "_get_engines_for_build", lambda: engines)
        for engine in engines:
            target = tmp_path / str(engine["target_path"])
            target.mkdir(parents=True)
            for required_file in engine.get("required_files", []):
                required_path = target / str(required_file)
                required_path.parent.mkdir(parents=True, exist_ok=True)
                required_path.write_bytes(b"fixture")
            for sub_model in engine.get("sub_models", []):
                subdir = target / str(sub_model["target_subdir"])
                subdir.mkdir(parents=True)
                (subdir / "model.bin").write_bytes(b"fixture")
            for component in engine.get("third_party_components", []):
                component_dir = target / str(component["target_subdir"])
                component_dir.mkdir(parents=True)
                (component_dir / "config.json").write_text("{}", encoding="utf-8")

        assert builder.validate_prepared_models(tmp_path) == []
        (tmp_path / "models/qwen3_asr/model.safetensors").write_bytes(b"damaged")
        assert any(
            "SHA-256 mismatch: model.safetensors" in error for error in builder.validate_prepared_models(tmp_path)
        )

    def test_prepared_models_reject_unlisted_engine(self, tmp_path: Path) -> None:
        from blc_portable.engine_pack.builder import validate_prepared_models

        (tmp_path / "models/paraformer").mkdir(parents=True)
        errors = validate_prepared_models(tmp_path)
        assert "unexpected engine directory: paraformer" in errors

    def test_fixture_uses_current_submodel_and_component_layout(self, tmp_path: Path) -> None:
        from blc_portable.engine_pack.builder import build_fixture

        build_fixture(tmp_path)
        assert not (tmp_path / "models/paraformer").exists()
        assert not (tmp_path / "models/whisper").exists()
        assert (tmp_path / "models/qwen3_asr/model.safetensors").is_file()
        assert (tmp_path / "models" / "funasr_nano" / "Qwen3-0.6B" / "component_metadata.json").is_file()

    def test_zip_and_manifest_omit_download_cache_and_system_files(self, tmp_path: Path) -> None:
        from zipfile import ZipFile

        from blc_portable.engine_pack.builder import build_file_list, create_zip

        staging = tmp_path / "staging"
        for relative in ("models/test/model.pt", "models/test/.cache/download.state", "models/test/example/.DS_Store"):
            file = staging / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"fixture")
        content = build_file_list(staging)
        archive = tmp_path / "engine.zip"
        create_zip(staging, archive)
        with ZipFile(archive) as package:
            assert set(package.namelist()) == set(content) == {"models/test/model.pt"}

    def test_cache_copy_preserves_sources_and_checks_missing_component(
        self,
        tmp_path: Path,
        monkeypatch: MonkeyPatch,
    ) -> None:
        from blc_portable.engine_pack import builder

        cache = tmp_path / ".model_cache"
        for engine in builder.load_engines():
            directory = cache / engine.engine_id
            directory.mkdir(parents=True)
            (directory / "model.pt").write_bytes(b"fixture")
        retired = cache / "paraformer"
        retired.mkdir()
        (retired / "model.pt").write_bytes(b"historic")

        monkeypatch.setattr(builder, "PORTABLE_DIR", tmp_path)
        staging = tmp_path / "staging"
        from blc_portable.engine_pack.downloader import _state_identity
        from model_catalog import load_engines

        (tmp_path / ".model_cache" / "download_state.json").write_text(
            json.dumps(
                {"identity": _state_identity(), "downloaded": [e.engine_id for e in load_engines()], "progress": {}}
            ),
            encoding="utf-8",
        )
        builder.copy_from_cache(staging)

        assert (retired / "model.pt").read_bytes() == b"historic"
        assert not (staging / "models/paraformer").exists()
        assert (staging / "models/funasr_nano/model.pt").read_bytes() == b"fixture"
        errors = builder.validate_prepared_models(staging)
        assert any("component directory missing or empty: Qwen3-0.6B" in error for error in errors)
