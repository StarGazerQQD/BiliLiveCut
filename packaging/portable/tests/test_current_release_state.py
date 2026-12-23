"""拒绝旧发行的安装及续传记录，保留当前版本完整验证。"""

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

_PORTABLE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PORTABLE_DIR / "src"))
sys.path.insert(0, str(_PORTABLE_DIR / "config"))
sys.path.insert(0, str(_PORTABLE_DIR / "tests"))

from blc_portable.payload.manifest import RELEASE_VERSION, SOURCE_COMMIT_FULL, SOURCE_COMMIT_SHORT


def test_payload_core_schema_matches_business_database() -> None:
    from blc_portable.payload.manifest import _get_core_api_level

    from app.db.schema import CURRENT_SCHEMA_VERSION

    assert _get_core_api_level() == CURRENT_SCHEMA_VERSION


def test_payload_refuses_unsupported_compression_before_content_validation(tmp_path: Path) -> None:
    from blc_portable.payload.manifest import validate_manifest
    from payload_helpers import manifest_for_zip

    payload = tmp_path / "archive.zip"
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_LZMA) as archive:
        archive.write(_PORTABLE_DIR.parent.parent / "LICENSE", "LICENSE")
    assert any("压缩方式" in message for message in validate_manifest(manifest_for_zip(payload), payload))


def test_payload_rejects_wrong_core_schema(tmp_path: Path) -> None:
    from blc_portable.payload.manifest import _get_core_api_level, validate_manifest
    from payload_helpers import manifest_for_zip

    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.write(_PORTABLE_DIR.parent.parent / "LICENSE", "LICENSE")
    manifest = manifest_for_zip(payload)
    manifest["core_api_level"] = _get_core_api_level() - 1
    errors = validate_manifest(manifest, payload)
    assert any("core_api_level 不匹配" in error for error in errors)


@pytest.mark.parametrize("change", ["missing", "release_version", "source_commit", "model_definitions_sha256"])
def test_download_cache_requires_current_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    from blc_portable.engine_pack import builder, downloader
    from model_catalog import load_engines

    cache = tmp_path / ".model_cache"
    cache.mkdir()
    monkeypatch.setattr(builder, "PORTABLE_DIR", tmp_path)
    identity = downloader._state_identity()
    state = {"identity": identity, "downloaded": [e.engine_id for e in load_engines()], "progress": {}}
    if change == "missing":
        state.pop("identity")
    else:
        identity[change] = "old"
    path = cache / "download_state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    assert downloader.load_state(path)["downloaded"] == []
    staging = tmp_path / "staging"
    with pytest.raises(ValueError, match="当前发行版本"):
        builder.copy_from_cache(staging)
    assert not staging.exists()


def test_current_download_state_is_reusable(tmp_path: Path) -> None:
    from blc_portable.engine_pack import downloader

    state = {"identity": downloader._state_identity(), "downloaded": ["whisper"], "progress": {}}
    path = tmp_path / "download_state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    assert downloader.load_state(path) == state


@pytest.mark.parametrize(
    "field,value", [("release_version", "old"), ("source_commit", "0" * 40), ("release_version", None)]
)
def test_completed_staging_requires_current_release(tmp_path: Path, field: str, value: str | None) -> None:
    from blc_portable.launcher.model_downloader import _staging_complete

    marker = tmp_path / ".provision-complete.json"
    data = {"release_version": RELEASE_VERSION, "source_commit": SOURCE_COMMIT_FULL, "content_fingerprint": "a" * 64}
    marker.write_text(json.dumps(data), encoding="utf-8")
    assert _staging_complete(tmp_path, marker, "a" * 64, {"required_files": []})
    if value is None:
        data.pop(field)
    else:
        data[field] = value
    marker.write_text(json.dumps(data), encoding="utf-8")
    assert not _staging_complete(tmp_path, marker, "a" * 64, {"required_files": []})


@pytest.mark.parametrize("field,value", [("release_version", "old"), ("source_commit", "0" * 40)])
def test_runtime_entrypoints_reject_old_release(tmp_path: Path, field: str, value: str) -> None:
    from blc_portable.runtime import get_current_release_dir
    from blc_portable.runtime.activation import read_current_json, write_current_json
    from blc_portable.runtime.verifier import verify_runtime

    write_current_json(
        tmp_path, "current", RELEASE_VERSION, SOURCE_COMMIT_FULL, SOURCE_COMMIT_SHORT, "a" * 40, "b" * 64, "c" * 64
    )
    assert read_current_json(tmp_path) is not None
    path = tmp_path / "runtime/current.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data[field] = value
    path.write_text(json.dumps(data), encoding="utf-8")
    assert read_current_json(tmp_path) is None
    assert get_current_release_dir(tmp_path) is None
    ok, errors = verify_runtime(tmp_path)
    assert not ok and errors


@pytest.mark.parametrize("build_abi", ["cp311", "cp312"])
def test_abi3_payload_reuse_and_activation_preserve_build_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_abi: str
) -> None:
    import sysconfig

    from blc_portable.builders import lite
    from blc_portable.runtime.installer import install_from_payload
    from blc_portable.runtime.verifier import verify_runtime, verify_runtime_files
    from payload_helpers import manifest_for_zip

    payload = tmp_path / "source_payload.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.write(_PORTABLE_DIR.parent.parent / "LICENSE", "LICENSE")
        archive.writestr("app/cli.py", b"pass")
        archive.writestr("pyproject.toml", b"[project]")
        archive.writestr("app/accelerators/_rust_speedups.abi3.pyd", b"fixture")
    manifest = manifest_for_zip(payload)
    manifest["python_abi"] = build_abi
    manifest_path = tmp_path / "payload_manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(lite, "PAYLOAD_DIR", tmp_path)
    monkeypatch.setattr(lite, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(sysconfig, "get_platform", lambda: "win-amd64")
    if sys.version_info[:2] not in {(3, 11), (3, 12)}:
        with pytest.raises(RuntimeError, match="python_abi"):
            lite.build_payload_if_needed()
        return
    assert lite.build_payload_if_needed() == manifest
    if build_abi != f"cp3{sys.version_info.minor}":
        with monkeypatch.context() as platform:
            platform.setattr(sysconfig, "get_platform", lambda: "win-arm64")
            with pytest.raises(RuntimeError, match="python_abi"):
                lite.build_payload_if_needed()
    install_from_payload(tmp_path, payload, manifest, manifest["payload_sha256"], RELEASE_VERSION, SOURCE_COMMIT_SHORT)
    pointer = tmp_path / "runtime/current.json"
    info = json.loads(pointer.read_bytes())
    assert info["python_abi"] == f"cp3{sys.version_info.minor}"
    for activated in ("cp311", "cp312", "cp310", "cp313"):
        info["python_abi"] = activated
        pointer.write_text(json.dumps(info), encoding="utf-8")
        for verify in (verify_runtime, verify_runtime_files):
            ok, errors = verify(tmp_path)
            assert ok == (activated in {"cp311", "cp312"})
            if not ok:
                assert "python_abi" in errors[0]
    payload.write_bytes(b"corrupt")
    with pytest.raises(RuntimeError, match="SHA-256"):
        lite.build_payload_if_needed()


@pytest.mark.parametrize("extra", ["", "app/other.cp311-win_amd64.pyd", "app/EXTRA.DLL", "app/extra.so"])
def test_cross_abi_requires_only_the_stable_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str
) -> None:
    import sysconfig

    from blc_portable.payload.manifest import validate_manifest
    from payload_helpers import manifest_for_zip

    monkeypatch.setattr(sysconfig, "get_platform", lambda: "win-amd64")
    payload = tmp_path / "source.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.write(_PORTABLE_DIR.parent.parent / "LICENSE", "LICENSE")
        if extra:
            archive.writestr("app/accelerators/_rust_speedups.abi3.pyd", b"fixture")
            archive.writestr(extra, b"mixed")
    manifest = manifest_for_zip(payload)
    manifest["python_abi"] = "cp312" if sys.version_info.minor == 11 else "cp311"
    assert any("python_abi" in error for error in validate_manifest(manifest, payload))


@pytest.mark.parametrize("change", ["architecture", "manifest_sha256", "file", "startup", "source", "missing_bundle"])
def test_runtime_checks_installed_identity_and_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from blc_portable import runtime
    from blc_portable.runtime.installer import install_from_payload
    from blc_portable.runtime.verifier import verify_runtime, verify_runtime_files
    from payload_helpers import manifest_for_zip

    payload = tmp_path / "source.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.write(_PORTABLE_DIR.parent.parent / "LICENSE", "LICENSE")
        archive.writestr("app/cli.py", b"pass")
        archive.writestr("pyproject.toml", b"[project]")
    manifest = manifest_for_zip(payload)
    embedded = tmp_path / "payload_manifest.json"
    embedded.write_text(json.dumps(manifest), encoding="utf-8")
    release = install_from_payload(
        tmp_path, payload, manifest, manifest["payload_sha256"], RELEASE_VERSION, SOURCE_COMMIT_SHORT
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert runtime.get_current_release_dir(tmp_path) == release
    assert verify_runtime(tmp_path) == verify_runtime_files(tmp_path) == (True, [])
    if change == "source":
        monkeypatch.setattr(sys, "frozen", False)
        monkeypatch.setattr(runtime, "__file__", str(tmp_path / "src/blc_portable/runtime/__init__.py"))
        assert runtime._find_embedded_manifest() is None
        assert runtime.get_current_release_dir(tmp_path) == release
        assert verify_runtime_files(tmp_path) == (True, [])
        (release / "payload_manifest.json").write_bytes(b"{}")
        assert not verify_runtime(tmp_path)[0]
        return
    if change == "missing_bundle":
        monkeypatch.chdir(tmp_path)
        monkeypatch.delattr(sys, "_MEIPASS")
        assert not verify_runtime(tmp_path)[0]
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        embedded.write_bytes(b"{}")
        assert not verify_runtime_files(tmp_path)[0]
        return
    if change == "startup":
        from blc_portable.launcher.main import _python_environment

        monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
        for _ in range(2):
            subprocess.run(
                [sys.executable, "-S", "-c", "import cli"],
                cwd=release / "app",
                env=_python_environment(),
                check=True,
                timeout=20,
            )
            assert verify_runtime_files(tmp_path) == (True, [])
        return
    if change == "file":
        (release / "app/cli.py").write_bytes(b"None")
        assert not verify_runtime_files(tmp_path)[0]
        return
    if change == "architecture":
        path = runtime.get_current_json_path(tmp_path)
        info = json.loads(path.read_bytes())
        info["architecture"] = "invalid"
        path.write_text(json.dumps(info), encoding="utf-8")
    else:
        (release / "payload_manifest.json").write_bytes(embedded.read_bytes())
    assert runtime.get_current_release_dir(tmp_path) is None
    for verify in (verify_runtime, verify_runtime_files):
        ok, errors = verify(tmp_path)
        assert not ok and change in errors[0]


def test_locked_backup_does_not_fail_active_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import shutil

    from blc_portable.runtime.installer import install_from_payload
    from payload_helpers import manifest_for_zip

    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        for name in ("app/cli.py", "pyproject.toml", "LICENSE"):
            archive.write(_PORTABLE_DIR.parent.parent / name, name)
    manifest = manifest_for_zip(payload)
    args = (tmp_path, payload, manifest, manifest["payload_sha256"], RELEASE_VERSION, SOURCE_COMMIT_SHORT)
    release = install_from_payload(*args)
    (release / "original").write_bytes(b"preserve")

    def locked(path: Path) -> None:
        assert path.parent == release.parent and path.name.startswith(".backup-")
        raise PermissionError("backup locked")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", locked)
        assert install_from_payload(*args) == release
    assert "backup locked" in caplog.text
    assert (release / "app/cli.py").is_file()
    assert not (release / "original").exists()
    assert (tmp_path / "runtime/current.json").is_file()
    (backup,) = release.parent.glob(".backup-*")
    assert (backup / "original").read_bytes() == b"preserve"


@pytest.mark.parametrize("failure", ["directory", "pointer"])
def test_failed_reinstall_restores_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    from blc_portable.runtime.installer import install_from_payload
    from payload_helpers import manifest_for_zip

    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        for name in ("app/cli.py", "pyproject.toml", "LICENSE"):
            archive.write(_PORTABLE_DIR.parent.parent / name, name)
    manifest = manifest_for_zip(payload)
    args = (tmp_path, payload, manifest, manifest["payload_sha256"], RELEASE_VERSION, SOURCE_COMMIT_SHORT)
    release = install_from_payload(*args)
    pointer = tmp_path / "runtime/current.json"
    before = pointer.read_bytes()
    sentinel = release / "original"
    sentinel.write_bytes(b"preserve")
    replace = os.replace

    def fail_switch(src: Path, dst: Path) -> None:
        if dst == release and src.name.startswith("staging-"):
            assert (src / "payload_manifest.json").is_file()
            if failure == "directory":
                raise OSError("directory failed")
        if dst == pointer and failure == "pointer":
            raise OSError("pointer failed")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_switch)
    with pytest.raises(OSError, match=f"{failure} failed"):
        install_from_payload(*args)
    assert pointer.read_bytes() == before
    assert sentinel.read_bytes() == b"preserve"
    assert not pointer.with_suffix(".json.tmp").exists()
    assert not list(release.parent.glob(".backup-*"))
    assert not list(pointer.parent.glob("staging-*"))


@pytest.mark.parametrize("name", ["../release-old/LICENSE", r"..\release-old\LICENSE", r"app\cli.py"])
def test_installed_manifest_requires_canonical_relative_names(tmp_path: Path, name: str) -> None:
    from blc_portable.payload.manifest import cross_verify_installed
    from payload_helpers import manifest_for_zip

    payload = tmp_path / "payload.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.write(_PORTABLE_DIR.parent.parent / "LICENSE", "LICENSE")
    manifest = manifest_for_zip(payload)
    manifest["files"][name] = manifest["files"].pop("LICENSE")
    assert any("路径" in error for error in cross_verify_installed(tmp_path / "release", manifest))
