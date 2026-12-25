"""Windows Payload 原生模块构建契约测试。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING

import pytest

_PORTABLE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PORTABLE_ROOT / "src"))

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def _prepare_builder(monkeypatch: MonkeyPatch, tmp_path: Path) -> tuple[ModuleType, Path]:
    """将 Payload builder 指向隔离的伪仓库。"""
    from blc_portable.payload import builder

    portable_root = tmp_path / "packaging" / "portable"
    accelerator_dir = tmp_path / "app" / "accelerators"
    portable_root.mkdir(parents=True)
    accelerator_dir.mkdir(parents=True)

    monkeypatch.setattr(builder, "PORTABLE_ROOT", portable_root)
    monkeypatch.setattr(builder.sys, "platform", "win32")
    monkeypatch.setattr(builder, "_windows_extension_suffix", lambda: ".cp312-win_amd64.pyd")
    staging = tmp_path / "staging"
    (staging / "app/accelerators").mkdir(parents=True)
    for name in ("setup.py", "pyproject.toml", "README.md"):
        (staging / name).write_bytes(b"snapshot")
    license_file = staging / "tools/native/repeat/vendor/libsais/LICENSE"
    license_file.parent.mkdir(parents=True)
    license_file.write_bytes(b"Apache License 2.0 fixture")
    (staging / "tools/native/build_rust.py").write_bytes(b"snapshot")
    return builder, accelerator_dir


def test_nested_exclusions_are_shared_by_manifest_and_payload(tmp_path: Path) -> None:
    from blc_portable.payload import builder, file_plan

    keep = ["app/models/contracts.py", "frontend/dist/index.html", "frontend/dist/assets/index.js", ".env.example"]
    drop = [
        "app/sub/name.egg-info/PKG-INFO",
        "app/nested/build/bin.py",
        "app/sub/.git/config",
        "frontend/dist/.env",
        "frontend/dist/assets/__pycache__/data",
        "app/models/extra.egg-info/test",
        "frontend/src/app.ts",
        "app/sub/state.db",
    ]
    for name in keep + drop:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert file_plan.get_payload_file_list(tmp_path) == sorted(keep)
    assert builder._collect_included_files(tmp_path) == sorted(keep)


def test_payload_native_build_rejects_non_windows_host(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """固定为 win_x64 的 Payload 不得在其他平台生成。"""
    from blc_portable.payload import builder

    monkeypatch.setattr(builder.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="必须在 Windows 构建"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")


def test_native_snapshot_preserves_an_existing_directory(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    builder, _ = _prepare_builder(monkeypatch, tmp_path)
    workspace = tmp_path / "native_snapshot"
    workspace.mkdir()
    marker = workspace / "busy"
    marker.write_bytes(b"owned")
    with pytest.raises(FileExistsError):
        builder._compile_and_copy_native_modules(tmp_path / "staging")
    assert marker.read_bytes() == b"owned"


def test_payload_native_build_rejects_false_success(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """构建命令返回零但目标文件缺失时必须失败。"""
    builder, _accelerator_dir = _prepare_builder(monkeypatch, tmp_path)

    def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="缺少必需原生模块：rust"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")
    assert not (tmp_path / "native_snapshot").exists()


def test_payload_native_build_requires_rust(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """Release 契约要求 Rust 时，构建器不得把 Rust 编译失败当作成功。"""
    builder, _accelerator_dir = _prepare_builder(monkeypatch, tmp_path)

    def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=1, stdout="cargo build failed", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="缺少必需原生模块：rust"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")


def test_payload_native_build_copies_only_windows_stable_abi(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """只复制稳定 ABI 的 Windows 模块，排除解释器专用与 Linux 产物。"""
    builder, accelerator_dir = _prepare_builder(monkeypatch, tmp_path)
    expected = {
        "build_rust.py": accelerator_dir / "_rust_speedups.abi3.pyd",
    }
    (accelerator_dir / "_rust_speedups.cp314-win_amd64.pyd").write_bytes(b"old")
    (accelerator_dir / "_rust_speedups.cpython-312-x86_64-linux-gnu.so").write_bytes(b"foreign")
    monkeypatch.setenv("CARGO_PROFILE_RELEASE_CODEGEN_UNITS", "4")

    def fake_run(command: list[str], *, cwd: str, env: dict[str, str], **_kwargs: object) -> SimpleNamespace:
        assert env["CARGO_PROFILE_RELEASE_CODEGEN_UNITS"] == "1"
        assert Path(cwd) not in (tmp_path, staging_dir)
        assert Path(command[1]).is_relative_to(cwd)
        assert Path(command[1]).read_bytes() == b"snapshot"
        assert command[2:] == ["--abi3"]
        output = Path(cwd) / "app/accelerators"
        script_name = Path(command[1]).name
        (output / expected[script_name].name).write_bytes(script_name.encode("ascii"))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    staging_dir = tmp_path / "staging"
    expected["build_rust.py"].write_bytes(b"local")
    result = builder._compile_and_copy_native_modules(staging_dir)
    assert os.environ["CARGO_PROFILE_RELEASE_CODEGEN_UNITS"] == "4"
    assert expected["build_rust.py"].read_bytes() == b"local"
    assert (staging_dir / "app/accelerators" / expected["build_rust.py"].name).read_bytes() == b"build_rust.py"

    assert (staging_dir / "app/accelerators/licenses/libsais-LICENSE.txt").read_bytes() == b"Apache License 2.0 fixture"
    assert "app/accelerators/licenses/libsais-LICENSE.txt" in builder._collect_included_files(staging_dir)
    assert result == {"rust": True}
    copied = {path.name for path in (staging_dir / "app" / "accelerators").iterdir() if path.is_file()}
    assert copied == {
        "_rust_speedups.abi3.pyd",
    }


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le"])
def test_payload_native_build_rejects_embedded_private_source_path(
    monkeypatch: MonkeyPatch, tmp_path: Path, encoding: str
) -> None:
    builder, accelerator_dir = _prepare_builder(monkeypatch, tmp_path)
    expected = {
        "build_rust.py": accelerator_dir / "_rust_speedups.abi3.pyd",
    }

    def fake_run(command: list[str], *, cwd: str, **_kwargs: object) -> SimpleNamespace:
        name = Path(command[1]).name
        content = str(tmp_path / "private-source.rs").encode(encoding)
        output = Path(cwd) / "app/accelerators"
        (output / expected[name].name).write_bytes(content)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    staging = tmp_path / "staging"
    with pytest.raises(RuntimeError, match="原生模块包含本机构建路径"):
        builder._compile_and_copy_native_modules(staging)
    assert not (staging / "app/accelerators/_rust_speedups.pyd").exists()
    assert not (staging / "app/accelerators/_rust_speedups.cp312-win_amd64.pyd").exists()
    assert not (staging / "app/accelerators/_rust_speedups.abi3.pyd").exists()


@pytest.mark.parametrize("stale", [False, True])
def test_payload_native_build_requires_fresh_rust_module(monkeypatch: MonkeyPatch, tmp_path: Path, stale: bool) -> None:
    builder, accelerator_dir = _prepare_builder(monkeypatch, tmp_path)
    if stale:
        (accelerator_dir / "_rust_speedups.abi3.pyd").write_bytes(b"stale")

    def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="缺少必需原生模块：rust"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")


def test_payload_rejects_build_with_only_cp312(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    builder, _ = _prepare_builder(monkeypatch, tmp_path)

    def build(*_args: object, cwd: str, **_kwargs: object) -> SimpleNamespace:
        (Path(cwd) / "app/accelerators/_rust_speedups.cp312-win_amd64.pyd").write_bytes(b"cp312")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", build)
    with pytest.raises(RuntimeError, match="缺少必需原生模块：rust"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")


def test_native_source_is_checked_without_shipping_sources(monkeypatch: MonkeyPatch) -> None:
    from blc_portable.payload import builder, source_snapshot

    def git(command: list[str], **_kwargs: object) -> SimpleNamespace:
        assert "tools/native/" in command
        path = "tools/native/rust/src/lib.rs\n" if "ls-files" in command else ""
        return SimpleNamespace(returncode=0, stdout=path, stderr="")

    monkeypatch.setattr(subprocess, "run", git)
    with pytest.raises(RuntimeError, match="tools/native/rust/src/lib.rs"):
        source_snapshot.verify_workspace_source_baseline("a" * 40)
    assert not builder._should_include("tools/native/rust/src/lib.rs")
