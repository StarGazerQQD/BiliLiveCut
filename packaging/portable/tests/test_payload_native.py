"""Windows Payload 原生模块构建契约测试。"""

from __future__ import annotations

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
    monkeypatch.setattr(builder.importlib.util, "find_spec", lambda _name: object())
    staging = tmp_path / "staging"
    (staging / "app/accelerators").mkdir(parents=True)
    for name in ("setup.py", "setup_c.py", "pyproject.toml", "README.md"):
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
    with pytest.raises(RuntimeError, match="缺少必需原生模块：c, cython, repeat, rust"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")
    assert not (tmp_path / "native_snapshot").exists()


def test_payload_native_build_requires_rust(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """Release 契约要求 Rust 时，构建器不得把 Rust 编译失败当作成功。"""
    builder, accelerator_dir = _prepare_builder(monkeypatch, tmp_path)

    def fake_run(command: list[str], *, cwd: str, **_kwargs: object) -> SimpleNamespace:
        accelerator_dir = Path(cwd) / "app/accelerators"
        script_name = Path(command[1]).name
        if script_name == "setup_c.py":
            (accelerator_dir / "_c_speedups.cp312-win_amd64.pyd").write_bytes(b"c")
        elif script_name == "setup.py":
            (accelerator_dir / "_cython_speedups.cp312-win_amd64.pyd").write_bytes(b"cython")
            (accelerator_dir / "_repeat_speedups.cp312-win_amd64.pyd").write_bytes(b"repeat")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="缺少必需原生模块：rust"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")


def test_payload_native_build_copies_only_current_windows_abi(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """只复制当前 ABI 的 Windows 模块，排除旧 ABI 与 Linux 产物。"""
    builder, accelerator_dir = _prepare_builder(monkeypatch, tmp_path)
    expected = {
        "setup_c.py": accelerator_dir / "_c_speedups.cp312-win_amd64.pyd",
        "setup.py": accelerator_dir / "_cython_speedups.cp312-win_amd64.pyd",
        "build_rust.py": accelerator_dir / "_rust_speedups.cp312-win_amd64.pyd",
    }
    (accelerator_dir / "_cython_speedups.cp314-win_amd64.pyd").write_bytes(b"old")
    (accelerator_dir / "_repeat_speedups.cp314-win_amd64.pyd").write_bytes(b"old")
    (accelerator_dir / "_c_speedups.cpython-312-x86_64-linux-gnu.so").write_bytes(b"foreign")

    def fake_run(command: list[str], *, cwd: str, **_kwargs: object) -> SimpleNamespace:
        assert Path(cwd) not in (tmp_path, staging_dir)
        assert Path(command[1]).is_relative_to(cwd)
        assert Path(command[1]).read_bytes() == b"snapshot"
        output = Path(cwd) / "app/accelerators"
        script_name = Path(command[1]).name
        if script_name in {"setup.py", "setup_c.py"}:
            assert command[-2:] == ["--inplace", "--force"]
        (output / expected[script_name].name).write_bytes(script_name.encode("ascii"))
        if script_name == "setup.py":
            (output / "_repeat_speedups.cp312-win_amd64.pyd").write_bytes(b"repeat")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    staging_dir = tmp_path / "staging"
    expected["setup.py"].write_bytes(b"local")
    result = builder._compile_and_copy_native_modules(staging_dir)
    assert expected["setup.py"].read_bytes() == b"local"
    assert (staging_dir / "app/accelerators" / expected["setup.py"].name).read_bytes() == b"setup.py"

    assert (staging_dir / "app/accelerators/licenses/libsais-LICENSE.txt").read_bytes() == b"Apache License 2.0 fixture"
    assert "app/accelerators/licenses/libsais-LICENSE.txt" in builder._collect_included_files(staging_dir)
    assert result == {"c": True, "cython": True, "repeat": True, "rust": True}
    copied = {path.name for path in (staging_dir / "app" / "accelerators").iterdir() if path.is_file()}
    assert copied == {
        "_c_speedups.cp312-win_amd64.pyd",
        "_cython_speedups.cp312-win_amd64.pyd",
        "_rust_speedups.cp312-win_amd64.pyd",
        "_repeat_speedups.cp312-win_amd64.pyd",
    }


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le"])
def test_payload_native_build_rejects_embedded_private_source_path(
    monkeypatch: MonkeyPatch, tmp_path: Path, encoding: str
) -> None:
    builder, accelerator_dir = _prepare_builder(monkeypatch, tmp_path)
    expected = {
        "setup_c.py": accelerator_dir / "_c_speedups.cp312-win_amd64.pyd",
        "setup.py": accelerator_dir / "_cython_speedups.cp312-win_amd64.pyd",
        "build_rust.py": accelerator_dir / "_rust_speedups.cp312-win_amd64.pyd",
    }

    def fake_run(command: list[str], *, cwd: str, **_kwargs: object) -> SimpleNamespace:
        name = Path(command[1]).name
        content = str(tmp_path / "private-source.rs").encode(encoding) if name == "build_rust.py" else b"native"
        output = Path(cwd) / "app/accelerators"
        (output / expected[name].name).write_bytes(content)
        if name == "setup.py":
            (output / "_repeat_speedups.cp312-win_amd64.pyd").write_bytes(b"repeat")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    staging = tmp_path / "staging"
    with pytest.raises(RuntimeError, match="原生模块包含本机构建路径"):
        builder._compile_and_copy_native_modules(staging)
    assert not (staging / "app/accelerators/_rust_speedups.pyd").exists()
    assert not (staging / "app/accelerators/_rust_speedups.cp312-win_amd64.pyd").exists()


@pytest.mark.parametrize("stale", [False, True])
def test_payload_native_build_requires_fresh_repeat_module(
    monkeypatch: MonkeyPatch, tmp_path: Path, stale: bool
) -> None:
    builder, accelerator_dir = _prepare_builder(monkeypatch, tmp_path)
    if stale:
        (accelerator_dir / "_repeat_speedups.cp312-win_amd64.pyd").write_bytes(b"stale")
    expected = {
        "setup_c.py": "_c_speedups.cp312-win_amd64.pyd",
        "setup.py": "_cython_speedups.cp312-win_amd64.pyd",
        "build_rust.py": "_rust_speedups.cp312-win_amd64.pyd",
    }

    def fake_run(command: list[str], *, cwd: str, **_kwargs: object) -> SimpleNamespace:
        (Path(cwd) / "app/accelerators" / expected[Path(command[1]).name]).write_bytes(b"native")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="缺少必需原生模块：repeat"):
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
