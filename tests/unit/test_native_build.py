from __future__ import annotations

import runpy
import subprocess
from distutils.ccompiler import new_compiler
from pathlib import Path

import pytest
import setuptools
import yaml
from setuptools import Distribution, Extension

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("standard", ["-std=c++17", "/std:c++17"])
def test_mixed_extension_uses_language_specific_compiler_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standard: str
) -> None:
    # 在编译器进程边界记录真实 setuptools 调用，不模拟扩展构建逻辑。
    monkeypatch.setattr(setuptools, "setup", lambda **kwargs: None)
    native_build = runpy.run_path(str(ROOT / "setup.py"))["NativeBuildExt"]
    c_source, cpp_source = tmp_path / "helper.c", tmp_path / "module.cpp"
    c_source.write_text("int helper(void) { return 42; }", encoding="utf-8")
    cpp_source.write_text('extern "C" int helper(void);', encoding="utf-8")
    extension = Extension("fixture", sources=[str(c_source), str(cpp_source)], language="c++")
    extension.extra_compile_args = ["-O3", standard]
    sources, objects, depends = extension.sources, extension.extra_objects, extension.depends
    command = native_build(Distribution({"ext_modules": [extension]}))
    command.ensure_finalized()
    command.build_temp = str(tmp_path / "objects")
    command.build_lib = str(tmp_path / "output")
    command.compiler = new_compiler(compiler="unix", force=True)
    command.compiler.set_executables(
        compiler_so="clang", compiler_cxx="clang++", linker_so_cxx="clang++ -shared", linker_exe_cxx="clang++"
    )
    invocations: list[list[str]] = []

    def check_call(arguments: list[str], **kwargs: object) -> int:
        invocations.append(arguments)
        return 0

    monkeypatch.setattr(subprocess, "check_call", check_call)
    command.build_extension(extension)
    c_call = next(call for call in invocations if "-c" in call and str(c_source) in call)
    cpp_call = next(call for call in invocations if "-c" in call and str(cpp_source) in call)
    assert any("-shared" in call for call in invocations), invocations
    link_call = next(call for call in invocations if "-shared" in call)
    assert "-O3" in c_call and standard not in c_call
    assert standard in cpp_call
    assert any(argument.endswith("helper.o") for argument in link_call)
    assert any(argument.endswith("module.o") for argument in link_call)
    assert extension.sources is sources and extension.extra_objects is objects and extension.depends is depends


def test_macos_requires_compiled_native_extensions_before_full_tests() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["test-macos"]
    assert job["env"]["BLC_SKIP_C_EXTENSIONS"] == "0"
    assert job["env"]["CC"] == "clang" and job["env"]["CXX"] == "clang++"
    commands = [step.get("run", "") for step in job["steps"]]
    native = next(
        index
        for index, text in enumerate(commands)
        if "import _cython_speedups, _repeat_speedups, _rust_speedups" in text
    )
    assert native < commands.index('python scripts/run_coverage.py 2>&1 | tee "$RUNNER_TEMP/pytest-output-suite.log"')


def test_native_build_ext_invokes_rust_builder_for_wheel_and_inplace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLC_SKIP_C_EXTENSIONS", raising=False)
    monkeypatch.delenv("BLC_SKIP_RUST_EXTENSION", raising=False)
    monkeypatch.setattr(setuptools, "setup", lambda **kwargs: None)
    setup_ns = runpy.run_path(str(ROOT / "setup.py"))
    native_dist = setup_ns["NativeDistribution"]
    native_build = setup_ns["NativeBuildExt"]

    dist = native_dist({})
    assert dist.has_ext_modules() is True

    targets: list[Path] = []
    fake_script = tmp_path / "tools" / "native" / "build_rust.py"
    fake_script.parent.mkdir(parents=True)
    fake_script.write_text(
        "def check_rust():\n    return True\n"
        "def build(target_dir=None):\n    RECORDER.append(target_dir)\n    return True\n",
        encoding="utf-8",
    )

    real_run_path = runpy.run_path

    def fake_run_path(path_name: str, init_globals: dict | None = None) -> dict:
        if Path(path_name).name == "build_rust.py":
            return real_run_path(str(fake_script), init_globals={"RECORDER": targets})
        return real_run_path(path_name, init_globals=init_globals)

    monkeypatch.setattr(runpy, "run_path", fake_run_path)

    cmd_wheel = native_build(dist)
    cmd_wheel.ensure_finalized()
    cmd_wheel.build_lib = str(tmp_path / "wheel_lib")
    cmd_wheel.inplace = False
    cmd_wheel.extensions = []
    cmd_wheel.run()
    assert targets[-1] == tmp_path / "wheel_lib" / "app" / "accelerators"

    cmd_inplace = native_build(dist)
    cmd_inplace.ensure_finalized()
    cmd_inplace.build_lib = str(tmp_path / "wheel_lib")
    cmd_inplace.inplace = True
    cmd_inplace.extensions = []
    cmd_inplace.run()
    assert targets[-1] == ROOT / "app" / "accelerators"
