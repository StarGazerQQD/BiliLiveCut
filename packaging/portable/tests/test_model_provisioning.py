"""Content-addressed, resumable model-provisioning regressions."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pytest import MonkeyPatch

_portable_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_portable_dir / "src"))
sys.path.insert(0, str(_portable_dir / "config"))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _write_files(root: Path, relative_paths: list[str], payload: bytes = b"fixture") -> None:
    for relative in relative_paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)


@pytest.mark.parametrize("corruption", ["truncated", "same-size", "missing-component"])
def test_resume_validates_pinned_bytes_and_nested_components(tmp_path: Path, corruption: str) -> None:
    from blc_portable.launcher.model_downloader import _staging_complete
    from blc_portable.payload.manifest import RELEASE_VERSION, SOURCE_COMMIT_FULL

    marker = tmp_path / ".provision-complete.json"
    marker.write_text(
        json.dumps(
            {"release_version": RELEASE_VERSION, "source_commit": SOURCE_COMMIT_FULL, "content_fingerprint": "abc"}
        ),
        encoding="utf-8",
    )
    _write_files(tmp_path, ["model.bin", "tokenizer/config.json"])
    definition = {
        "required_files": ["model.bin"],
        "files": {"model.bin": {"size": 7, "sha256": hashlib.sha256(b"fixture").hexdigest()}},
        "component_dirs": ["tokenizer"],
    }
    assert _staging_complete(tmp_path, marker, "abc", definition)
    if corruption == "missing-component":
        (tmp_path / "tokenizer/config.json").unlink()
    else:
        (tmp_path / "model.bin").write_bytes(b"damaged" if corruption == "same-size" else b"bad")
    assert not _staging_complete(tmp_path, marker, "abc", definition)


def test_retry_keeps_valid_downloads_and_replaces_only_damaged_staging(tmp_path: Path) -> None:
    from blc_portable.launcher.model_downloader import _discard_damaged_downloads

    staging = tmp_path / ".model-staging/qwen"
    _write_files(staging, ["config.json", "weights.bin"])
    _write_files(tmp_path / "models/qwen", ["weights.bin"])
    expected = {"size": 7, "sha256": hashlib.sha256(b"fixture").hexdigest()}
    (staging / "weights.bin").write_bytes(b"damaged")
    definition = {"files": {"config.json": expected, "weights.bin": expected}}
    _discard_damaged_downloads(tmp_path / ".model-staging", staging, definition)
    assert (staging / "config.json").read_bytes() == b"fixture"
    assert not (staging / "weights.bin").exists()
    assert (tmp_path / "models/qwen/weights.bin").read_bytes() == b"fixture"


def test_modelscope_discards_damaged_bytes_before_snapshot(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher import model_downloader

    target = tmp_path / "staging"
    _write_files(target, ["keep.bin", "replace.bin"])
    (target / "replace.bin").write_bytes(b"damaged")
    expected = {"size": 7, "sha256": hashlib.sha256(b"fixture").hexdigest()}
    definition = {"model_id": "root", "files": {"keep.bin": expected, "replace.bin": expected}}

    def snapshot(repo: str, path: Path, revision: str | None, endpoint: str) -> None:
        assert (path / "keep.bin").read_bytes() == b"fixture"
        assert not (path / "replace.bin").exists()
        (path / "replace.bin").write_bytes(b"fixture")

    monkeypatch.setattr(model_downloader, "download_ms_snapshot", snapshot)
    model_downloader._download_ms_components("engine", target, definition)
    assert (target / "replace.bin").read_bytes() == b"fixture"


def test_completed_engine_staging_resumes_without_network(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """A completed fingerprint staging directory survives restart and commits offline."""
    from blc_portable.engine_pack.identity import desired_engine_records
    from blc_portable.launcher import model_downloader
    from model_catalog import load_engines

    engines = load_engines()
    desired = desired_engine_records(engines)
    nano = next(engine for engine in engines if engine.engine_id == "funasr_nano")
    fingerprint = str(desired[nano.engine_id]["content_fingerprint"])
    from blc_portable.payload.manifest import RELEASE_VERSION, SOURCE_COMMIT_FULL

    staging = (
        tmp_path / ".model-staging" / f"{RELEASE_VERSION}-{SOURCE_COMMIT_FULL}" / f"{nano.engine_id}-{fingerprint[:16]}"
    )
    _write_files(staging, [*nano.required_files, "Qwen3-0.6B/config.json"])
    (staging / ".provision-complete.json").write_text(
        json.dumps(
            {
                "release_version": RELEASE_VERSION,
                "source_commit": SOURCE_COMMIT_FULL,
                "content_fingerprint": fingerprint,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        model_downloader,
        "_download_hf_model",
        lambda *_args, **_kwargs: pytest.fail("completed staging must avoid Hugging Face"),
    )
    monkeypatch.setattr(
        model_downloader,
        "download_ms_snapshot",
        lambda *_args, **_kwargs: pytest.fail("reusable engines must avoid ModelScope"),
    )

    replace = os.replace

    def fail_publish(src: Path, dst: Path) -> None:
        if dst == tmp_path / "models" / nano.engine_id:
            raise PermissionError("installation blocked")
        replace(src, dst)

    with monkeypatch.context() as filesystem:
        filesystem.setattr(os, "replace", fail_publish)
        with pytest.raises(PermissionError, match="installation blocked"):
            model_downloader.download_all_engines(tmp_path, config_dir=_portable_dir / "config")
    marker = staging.parent / f"{staging.name}.provision-complete.json"
    assert marker.is_file() and staging.is_dir()
    result = model_downloader.download_all_engines(tmp_path, config_dir=_portable_dir / "config")
    assert not marker.exists()
    assert not (tmp_path / "models" / nano.engine_id / ".provision-complete.json").exists()

    assert result["network_requests"] == 0
    assert result["resumed_staging"] == ["funasr_nano"]
    assert (tmp_path / "models" / "funasr_nano" / nano.required_files[0]).is_file()


def test_later_download_failure_preserves_earlier_engine_success(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """A later engine failure cannot roll back an already committed engine."""
    from blc_portable.engine_pack.installer import reusable_engine_ids
    from blc_portable.launcher import model_downloader
    from model_catalog import get_engine_by_id

    nano = get_engine_by_id("funasr_nano")
    assert nano is not None

    def download_nano(_repo: str, target: Path, _revision: str | None, endpoint: str) -> None:
        _write_files(target, [*nano.required_files, "Qwen3-0.6B/config.json"])

    def fail_qwen(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected second-engine failure")

    monkeypatch.setattr(model_downloader, "download_ms_snapshot", download_nano)
    monkeypatch.setattr(model_downloader, "_download_hf_model", fail_qwen)

    with pytest.raises(RuntimeError, match="injected second-engine failure"):
        model_downloader.download_all_engines(
            tmp_path, config_dir=_portable_dir / "config", optional_models=("qwen3_asr",)
        )

    reusable, _ = reusable_engine_ids(tmp_path / "models", full_rehash=True)
    assert reusable == {"funasr_nano"}
    assert (tmp_path / "models" / "funasr_nano").is_dir()


@pytest.mark.parametrize(("main", "sub"), [(None, None), ("primary", None), (None, "secondary")])
def test_independent_model_revisions(
    tmp_path: Path, monkeypatch: MonkeyPatch, main: str | None, sub: str | None
) -> None:
    from blc_portable.launcher import model_downloader

    calls: list[tuple[str, str | None]] = []

    def snapshot(model: str, target: Path, revision: str | None, endpoint: str) -> None:
        calls.append((model, revision))

    monkeypatch.setattr(model_downloader, "download_ms_snapshot", snapshot)
    definition = {"model_id": "root", "revision": main, "sub_models": [{"model_id": "nested", "revision": sub}]}
    assert model_downloader._download_ms_components("engine", tmp_path, definition) == 2
    assert calls == [("root", main), ("nested", sub)]


def test_modelscope_retry_uses_selected_endpoint(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher import model_downloader
    from huggingface_hub.errors import FileMetadataError

    endpoints = ("https://first.invalid", "https://second.invalid")
    calls: list[tuple[str, str | None]] = []

    def snapshot(model: str, target: Path, revision: str | None, endpoint: str) -> None:
        calls.append((endpoint, revision))
        if endpoint == endpoints[0]:
            raise FileMetadataError("missing metadata")

    monkeypatch.setattr(model_downloader, "MODELSCOPE_MIRRORS", endpoints)
    monkeypatch.setattr(model_downloader, "download_ms_snapshot", snapshot)
    model_downloader._download_locked_model("engine", "modelscope", "repo", tmp_path, "pinned")
    assert calls == [(endpoint, "pinned") for endpoint in endpoints]


def test_fingerprint_ignores_display_and_release_metadata() -> None:
    """Only immutable model content inputs affect an engine fingerprint."""
    from dataclasses import replace

    from blc_portable.engine_pack.identity import catalog_engine_identity, engine_fingerprint
    from model_catalog import get_engine_by_id

    engine = get_engine_by_id("sensevoice")
    assert engine is not None
    renamed = replace(engine, display_name="A future app release label")

    assert engine_fingerprint(catalog_engine_identity(engine)) == engine_fingerprint(catalog_engine_identity(renamed))


def test_repair_rehashes_and_downloads_only_damaged_engine(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.engine_pack.installer import install_engine_from_staging
    from blc_portable.launcher import model_downloader
    from model_catalog import load_engines

    engines = [e for e in load_engines() if e.engine_id in {"funasr_nano", "sensevoice"}]
    for engine in engines:
        staging = tmp_path / "seed" / engine.engine_id
        _write_files(
            staging,
            [*engine.required_files, *(f"{c.target_subdir}/config.json" for c in engine.third_party_components)],
        )
        install_engine_from_staging(tmp_path, engine.engine_id, staging)
    auxiliary = next(engine for engine in engines if engine.engine_id == "sensevoice")
    damaged = tmp_path / "models/sensevoice" / auxiliary.required_files[0]
    damaged.write_bytes(b"damaged")  # 与 fixture 等长，快速大小检查无法辨识。
    calls: list[str] = []

    def download(repo: str, target: Path, revision: str | None, endpoint: str) -> None:
        calls.append(repo)
        _write_files(target, list(auxiliary.required_files))

    monkeypatch.setattr(model_downloader, "download_ms_snapshot", download)
    monkeypatch.setattr(
        model_downloader, "_download_hf_model", lambda *args: pytest.fail("unselected Qwen must be omitted")
    )
    result = model_downloader.provision_models(
        tmp_path,
        config_dir=_portable_dir / "config",
        expected_filename="missing.zip",
        expected_crc32="",
        expected_sha256="",
        user_engine_pack_path=None,
        offline=False,
        fallback_online=False,
        repair=True,
    )
    assert result["installed_engines"] == ["sensevoice"] and calls == [auxiliary.repository]
    assert damaged.read_bytes() == b"fixture"
