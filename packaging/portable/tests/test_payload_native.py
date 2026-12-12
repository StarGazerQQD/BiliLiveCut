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
    license_file = tmp_path / "tools/native/repeat/vendor/libsais/LICENSE"
    license_file.parent.mkdir(parents=True)
    license_file.write_bytes(b"Apache License 2.0 fixture")
    return builder, accelerator_dir


def test_payload_native_build_rejects_non_windows_host(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """固定为 win_x64 的 Payload 不得在其他平台生成。"""
    from blc_portable.payload import builder

    monkeypatch.setattr(builder.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="必须在 Windows 构建"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")


def test_payload_native_build_rejects_false_success(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """构建命令返回零但目标文件缺失时必须失败。"""
    builder, _accelerator_dir = _prepare_builder(monkeypatch, tmp_path)

    def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="缺少必需原生模块：c, cython, repeat, rust"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")


def test_payload_native_build_requires_rust(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    """Release 契约要求 Rust 时，构建器不得把 Rust 编译失败当作成功。"""
    builder, accelerator_dir = _prepare_builder(monkeypatch, tmp_path)

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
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

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        script_name = Path(command[1]).name
        if script_name in {"setup.py", "setup_c.py"}:
            assert command[-2:] == ["--inplace", "--force"]
        expected[script_name].write_bytes(script_name.encode("ascii"))
        if script_name == "setup.py":
            (accelerator_dir / "_repeat_speedups.cp312-win_amd64.pyd").write_bytes(b"repeat")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    staging_dir = tmp_path / "staging"
    result = builder._compile_and_copy_native_modules(staging_dir)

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

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        name = Path(command[1]).name
        content = str(tmp_path / "private-source.rs").encode(encoding) if name == "build_rust.py" else b"native"
        expected[name].write_bytes(content)
        if name == "setup.py":
            (accelerator_dir / "_repeat_speedups.cp312-win_amd64.pyd").write_bytes(b"repeat")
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

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        (accelerator_dir / expected[Path(command[1]).name]).write_bytes(b"native")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="缺少必需原生模块：repeat"):
        builder._compile_and_copy_native_modules(tmp_path / "staging")
