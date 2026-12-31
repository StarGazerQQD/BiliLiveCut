from __future__ import annotations

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest
import setuptools
import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_native_api_requires_version_and_callable_exports() -> None:
    from app.accelerators import dispatcher

    assert "版本" in str(dispatcher._native_incompatibility(SimpleNamespace()))
    assert "版本" in str(dispatcher._native_incompatibility(SimpleNamespace(BLC_API_VERSION=1)))
    assert "版本" in str(dispatcher._native_incompatibility(SimpleNamespace(BLC_API_VERSION=2)))
    assert "版本" in str(dispatcher._native_incompatibility(SimpleNamespace(BLC_API_VERSION=3)))
    assert "版本" in str(dispatcher._native_incompatibility(SimpleNamespace(BLC_API_VERSION=4)))
    incomplete = SimpleNamespace(BLC_API_VERSION=5, fast_aho_has_match=None)
    assert "fast_aho_has_match" in str(dispatcher._native_incompatibility(incomplete))
    if dispatcher._rust_backend is not None:
        assert dispatcher._native_incompatibility(dispatcher._rust_backend) is None


def test_native_distribution_respects_skip_extensions_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setuptools, "setup", lambda **kwargs: None)
    monkeypatch.setenv("BLC_SKIP_C_EXTENSIONS", "1")
    skipped_dist = runpy.run_path(str(ROOT / "setup.py"))["NativeDistribution"]({})
    assert skipped_dist.has_ext_modules() is False

    monkeypatch.setenv("BLC_SKIP_C_EXTENSIONS", "0")
    active_dist = runpy.run_path(str(ROOT / "setup.py"))["NativeDistribution"]({})
    assert active_dist.has_ext_modules() is True


def test_native_build_ext_fails_closed_when_rust_required_but_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLC_SKIP_C_EXTENSIONS", raising=False)
    monkeypatch.delenv("BLC_SKIP_RUST_EXTENSION", raising=False)
    monkeypatch.setenv("BLC_REQUIRE_NATIVE", "1")
    monkeypatch.setattr(setuptools, "setup", lambda **kwargs: None)
    setup_ns = runpy.run_path(str(ROOT / "setup.py"))
    dist = setup_ns["NativeDistribution"]({})
    native_build = setup_ns["NativeBuildExt"]

    fake_script = tmp_path / "tools" / "native" / "build_rust.py"
    fake_script.parent.mkdir(parents=True)
    fake_script.write_text(
        "def check_rust():\n    return False\ndef build(target_dir=None):\n    return False\n",
        encoding="utf-8",
    )
    real_run_path = runpy.run_path

    def fake_run_path(path_name: str, init_globals: dict | None = None) -> dict:
        if Path(path_name).name == "build_rust.py":
            return real_run_path(str(fake_script), init_globals=init_globals)
        return real_run_path(path_name, init_globals=init_globals)

    monkeypatch.setattr(runpy, "run_path", fake_run_path)
    cmd = native_build(dist)
    cmd.ensure_finalized()
    cmd.build_lib = str(tmp_path / "wheel_lib")
    cmd.extensions = []
    with pytest.raises(RuntimeError, match="BLC_REQUIRE_NATIVE=1"):
        cmd.run()


def test_macos_requires_compiled_native_extensions_before_full_tests() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["test-macos"]
    assert job["env"]["BLC_SKIP_C_EXTENSIONS"] == "0"
    assert job["env"]["CC"] == "clang" and job["env"]["CXX"] == "clang++"
    commands = [step.get("run", "") for step in job["steps"]]
    native = next(index for index, text in enumerate(commands) if "from app.accelerators import _rust_speedups" in text)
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

    targets: list[tuple[Path, bool]] = []
    fake_script = tmp_path / "tools" / "native" / "build_rust.py"
    fake_script.parent.mkdir(parents=True)
    fake_script.write_text(
        "def check_rust():\n    return True\n"
        "def build(target_dir, *, prune_stale: bool) -> bool:\n"
        "    RECORDER.append((target_dir, prune_stale))\n    return True\n",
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
    assert targets[-1] == (tmp_path / "wheel_lib" / "app" / "accelerators", True)

    cmd_inplace = native_build(dist)
    cmd_inplace.ensure_finalized()
    cmd_inplace.build_lib = str(tmp_path / "wheel_lib")
    cmd_inplace.inplace = True
    cmd_inplace.extensions = []
    cmd_inplace.run()
    assert targets[-1] == (ROOT / "app" / "accelerators", False)

    cmd_editable = native_build(dist)
    cmd_editable.ensure_finalized()
    cmd_editable.build_lib = str(tmp_path / "temporary_wheel_lib")
    cmd_editable.inplace = False
    cmd_editable.editable_mode = True
    cmd_editable.extensions = []
    cmd_editable.run()
    assert len(targets) == 3
    assert targets[-1] == (ROOT / "app" / "accelerators", False)
