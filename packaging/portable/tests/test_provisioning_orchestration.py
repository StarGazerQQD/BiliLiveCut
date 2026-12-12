"""Production model-provisioning orchestration smoke tests.

These tests deliberately cross the managed-interpreter subprocess boundary.
The tiny provider only replaces the multi-gigabyte remote repositories; the
launcher command, helper module, content identities, staging transactions and
installed manifests are the production implementations.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import venv
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pytest import MonkeyPatch

_PORTABLE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PORTABLE_DIR / "src"))
sys.path.insert(0, str(_PORTABLE_DIR / "config"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_TINY_PROVIDER_ENV = "BLC_RELEASE_SMOKE_TINY_MODELS"
_FAIL_ENGINE_ENV = "BLC_RELEASE_SMOKE_FAIL_ENGINE"


def _enable_tiny_provider(monkeypatch: MonkeyPatch) -> None:
    """Enable the release-only provider for child processes."""
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv(_TINY_PROVIDER_ENV, "1")
    monkeypatch.delenv(_FAIL_ENGINE_ENV, raising=False)


def _write_required_files(root: Path, relative_paths: list[str]) -> None:
    """Create deterministic minimal files accepted by the current catalog."""
    for relative in relative_paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"fixture: {relative}\n".encode())


def _prepare_with_real_child(app_root: Path, optional: tuple[str, ...] = ()) -> dict[str, Any]:
    """Invoke the production helper using this test process interpreter."""
    from blc_portable.launcher.main import prepare_models

    return prepare_models(Path(sys.executable), app_root, optional_models=optional)


def test_repair_flag_reaches_real_provisioner(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher.main import prepare_models

    _enable_tiny_provider(monkeypatch)
    _prepare_with_real_child(tmp_path)
    installed = json.loads((tmp_path / "models/engine-pack-installed.json").read_text(encoding="utf-8"))
    relative = next(iter(installed["engines"]["funasr_nano"]["files"]))
    damaged = tmp_path / "models/funasr_nano" / relative
    original = damaged.read_bytes()
    damaged.write_bytes(b"x" * len(original))
    repaired = prepare_models(Path(sys.executable), tmp_path, repair=True)
    assert repaired["installed_engines"] == ["funasr_nano"]
    assert damaged.read_bytes() == original


def test_clean_install_runs_real_external_provisioner(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """A clean app root crosses the child boundary and commits the default Nano model."""
    _enable_tiny_provider(monkeypatch)

    from blc_portable.launcher.main import prepare_models

    environment = tmp_path / "clean-python"
    venv.EnvBuilder(with_pip=False).create(environment)
    interpreter = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    result = prepare_models(interpreter, tmp_path)

    assert result["source"] == "online_download"
    assert result["provider"] == "release_smoke_tiny"
    assert result["network_requests"] == 1
    assert result["installed_engines"] == ["funasr_nano"]
    assert Path(result["provisioning_interpreter"]) == interpreter.resolve()
    installed = json.loads((tmp_path / "models" / "engine-pack-installed.json").read_text(encoding="utf-8"))
    assert installed["schema_version"] == 7
    assert set(installed["engines"]) == {"funasr_nano"}


@pytest.mark.parametrize(
    "field,value,expected_requests", [("schema_version", 6, 1), ("release_version", "0.1.18.4-alpha", 0)]
)
def test_schema_change_reprovisions_but_release_provenance_reuses_content(
    tmp_path: Path, monkeypatch: MonkeyPatch, field: str, value: str | int, expected_requests: int
) -> None:
    _enable_tiny_provider(monkeypatch)
    _prepare_with_real_child(tmp_path)
    path = tmp_path / "models/engine-pack-installed.json"
    old = json.loads(path.read_text(encoding="utf-8"))
    old[field] = value
    path.write_text(json.dumps(old), encoding="utf-8")
    result = _prepare_with_real_child(tmp_path)
    assert result["source"] == ("online_download" if expected_requests else "already_installed")
    assert result["network_requests"] == expected_requests
    reused = _prepare_with_real_child(tmp_path)
    assert reused["source"] == "already_installed"


def test_relocated_frozen_provisioner_uses_explicit_config_root(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Frozen ``provisioner`` and ``provisioner-config`` roots may be siblings."""
    from blc_portable.builders import PROVISIONER_SOURCES
    from blc_portable.launcher import main as launcher_module

    _enable_tiny_provider(monkeypatch)
    source_root = tmp_path / "frozen" / "provisioner"
    config_root = tmp_path / "frozen" / "provisioner-config"
    for name in PROVISIONER_SOURCES:
        target = source_root / "blc_portable" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_PORTABLE_DIR / "src" / "blc_portable" / name, target)
    from version_loader import get_full_config

    shutil.copytree(_PORTABLE_DIR / "config", config_root)
    (config_root / "version.json").write_text(json.dumps(get_full_config()), encoding="utf-8")
    shared_config = source_root / "config"
    shared_config.mkdir()
    for name in ("__init__.py", "file_locks.py"):
        shutil.copy2(_PORTABLE_DIR.parents[1] / "config" / name, shared_config / name)
    app_root = tmp_path / "app"
    app_root.mkdir()
    environment = tmp_path / "clean-python"
    venv.EnvBuilder(with_pip=False).create(environment)
    interpreter = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(source_root.parent), raising=False)

    result = launcher_module.prepare_models(interpreter, app_root)

    assert result["provider"] == "release_smoke_tiny"
    assert result["network_requests"] == 1
    assert Path(result["provisioning_interpreter"]) == interpreter.resolve()


def test_hub_failure_preserves_runtime_and_completed_engine_for_retry(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """A later hub failure preserves Nano and the same child can resume."""
    _enable_tiny_provider(monkeypatch)
    monkeypatch.setenv(_FAIL_ENGINE_ENV, "qwen3_asr")

    with pytest.raises(RuntimeError, match="Injected release-smoke hub unavailable for engine qwen3_asr"):
        _prepare_with_real_child(tmp_path, ("qwen3_asr", "sensevoice"))

    assert Path(sys.executable).is_file()
    assert (tmp_path / "models" / "funasr_nano").is_dir()
    assert not (tmp_path / "models" / "qwen3_asr").exists()

    monkeypatch.delenv(_FAIL_ENGINE_ENV)
    result = _prepare_with_real_child(tmp_path, ("qwen3_asr", "sensevoice"))

    assert result["network_requests"] == 2
    assert result["reused_engines"] == ["funasr_nano"]
    assert set(result["installed_engines"]) == {"qwen3_asr", "sensevoice"}


def test_only_stale_engine_is_reprovisioned_through_real_child(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Changing one persisted identity causes exactly one provider request."""
    _enable_tiny_provider(monkeypatch)
    _prepare_with_real_child(tmp_path, ("qwen3_asr", "sensevoice"))
    manifest_path = tmp_path / "models" / "engine-pack-installed.json"
    installed = json.loads(manifest_path.read_text(encoding="utf-8"))
    installed["engines"]["funasr_nano"]["content_fingerprint"] = "0" * 64
    manifest_path.write_text(json.dumps(installed), encoding="utf-8")

    result = _prepare_with_real_child(tmp_path, ("qwen3_asr", "sensevoice"))

    assert result["network_requests"] == 1
    assert result["installed_engines"] == ["funasr_nano"]
    assert set(result["reused_engines"]) == {"qwen3_asr", "sensevoice"}


def test_tiny_provider_refuses_non_ci_use(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """Fixture model bytes can never be selected by a normal user launch."""
    from blc_portable.launcher import model_downloader

    monkeypatch.setenv(_TINY_PROVIDER_ENV, "1")
    monkeypatch.delenv("CI", raising=False)

    with pytest.raises(RuntimeError, match="restricted to CI release smoke tests"):
        model_downloader.download_all_engines(tmp_path, config_dir=_PORTABLE_DIR / "config")
