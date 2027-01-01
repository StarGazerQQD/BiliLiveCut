"""Release tooling must cover the complete tracked source set and fail closed."""

from __future__ import annotations

import ast
import hashlib
import io
import os
import subprocess
import sys
import sysconfig
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
import yaml

import conftest as release_pytest
from scripts import run_ruff

if TYPE_CHECKING:
    from _pytest.capture import CaptureFixture
    from _pytest.monkeypatch import MonkeyPatch


def test_model_audit_prunes_local_artifacts(tmp_path: Path) -> None:
    from scripts.release_audit import _python_sources

    for directory in ("app", ".local", "web/node_modules", ".venv", "src/build", "dist"):
        folder = tmp_path / directory
        folder.mkdir(parents=True)
        (folder / "module.py").touch()
    assert list(_python_sources(tmp_path)) == [tmp_path / "app/module.py"]


def test_release_audit_checks_real_revision_expressions() -> None:
    from scripts import release_audit

    result = release_audit.AuditResult()
    release_audit.check_resolved_revision(result)
    assert result.passed and not result.failed
    for main, child in (
        ("e.requested_revision", "s.resolved_revision"),
        ("e.resolved_revision", "s.requested_revision"),
        ("e.resolved_revision", "e.resolved_revision"),
        ("e.resolved_revision or e.requested_revision", "s.resolved_revision"),
    ):
        source = (
            "def _get_engines_for_build():  # resolved_revision\n"
            f"    return {{'engine_id': e.id, 'model_id': e.repository, 'revision': {main}, "
            f"'sub_models': [{{'model_id': s.repository, 'revision': {child}}}]}}"
        )
        assert not release_audit._builder_revisions_locked(ast.parse(source))


def test_tracked_ruff_scope_includes_previously_missed_files() -> None:
    """Ruff's release scope includes tracked sources and excludes pending deletions."""
    files = set(run_ruff.tracked_python_files())
    assert "packaging/portable/config/model_catalog.py" in files
    assert "scripts/run_coverage.py" in files
    assert all((run_ruff.REPO_ROOT / path).is_file() for path in files)


def test_fail_on_skip_option_sets_failing_exit_status() -> None:
    """A skipped test changes an otherwise successful release session to failure."""

    class Config:
        pluginmanager = SimpleNamespace(
            get_plugin=lambda _name: SimpleNamespace(
                stats={"skipped": [object()]},
                write_sep=lambda *_args, **_kwargs: None,
            )
        )

        @staticmethod
        def getoption(name: str) -> bool:
            return name == "--fail-on-skip"

    session = SimpleNamespace(config=Config(), exitstatus=pytest.ExitCode.OK)
    release_pytest.pytest_sessionfinish(session, pytest.ExitCode.OK)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED


def test_release_gate_cannot_disable_payload_or_portable_checks() -> None:
    """The release gate exposes no skip flags or reproducibility bypass."""
    source = (run_ruff.REPO_ROOT / "scripts" / "release_gate.py").read_text(encoding="utf-8")
    assert "--skip-payload" not in source
    assert "--skip-portable" not in source
    assert "--skip-reproducible" not in source


def test_ci_gate_runs_shared_checks_with_current_python(monkeypatch: MonkeyPatch) -> None:
    """本地 CI 门禁共用提交检查，不依赖 PATH 中的裸工具可执行文件。"""
    from scripts import ci_gate

    commands: list[list[str]] = []

    def capture_run(command: list[str], **_kwargs: object) -> bool:
        commands.append(command)
        return True

    monkeypatch.setattr(ci_gate, "_run", capture_run)
    monkeypatch.setattr(ci_gate, "_pytest", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(ci_gate.sys, "argv", ["ci_gate.py", "--skip-audit"])

    assert ci_gate.main() == 0
    assert commands[0] == [
        sys.executable,
        "-m",
        "pre_commit",
        "run",
        "--all-files",
        "--show-diff-on-failure",
    ]


@pytest.mark.parametrize("release", [False, True])
def test_gates_isolate_wheel_build_and_disable_downloads(monkeypatch: MonkeyPatch, release: bool) -> None:
    from scripts import ci_gate, release_gate

    gate = release_gate if release else ci_gate
    wheel = "tests/integration/test_wheel_frontend.py"
    calls: list[list[str]] = []
    audits: list[list[str]] = []

    def run(cmd: list[str], *, cwd: str, env: dict[str, str] | None) -> subprocess.CompletedProcess[bytes]:
        if cmd[1:2] == ["--prefix"]:
            audits.append(cmd[1:])
        if cmd[1:3] == ["-m", "pytest"]:
            assert env is not None and env["ASR_NO_MODEL_DOWNLOAD"] == "1"
            assert "--fail-on-skip" in cmd
            calls.append(cmd)
        return subprocess.CompletedProcess(cmd, int(wheel in cmd))

    monkeypatch.setenv("ASR_NO_MODEL_DOWNLOAD", "0")
    monkeypatch.setattr(gate.shutil, "which", lambda name: "npm.cmd" if name == "npm" else None)
    monkeypatch.setattr(sys, "argv", [gate.__file__])
    monkeypatch.setattr(subprocess, "run", run)
    assert gate.main() == 1
    assert audits == [
        ["--prefix", project, "audit", "--include=dev", "--audit-level=low"] for project in ("frontend", "docs")
    ]
    assert os.environ["ASR_NO_MODEL_DOWNLOAD"] == "0"
    [wheel_cmd] = [cmd for cmd in calls if cmd[3] == wheel]
    assert "--timeout=900" in wheel_cmd and not any(arg.startswith("--cov") for arg in wheel_cmd)
    [main_cmd] = [cmd for cmd in calls if cmd[3] == "tests/"]
    assert f"--ignore={wheel}" in main_cmd
    assert ("--cov=app" in main_cmd) == (not release)
    assert all("--timeout=120" in cmd for cmd in calls if cmd[3] != wheel)
    assert len({next(arg for arg in cmd if arg.startswith("--basetemp=")) for cmd in calls}) == len(calls)
    assert not gate._pytest(wheel)


@pytest.mark.parametrize("project", ["frontend", "docs"])
def test_npm_audit_failure_closes_local_ci(monkeypatch: MonkeyPatch, project: str) -> None:
    from scripts import ci_gate

    def run(cmd: list[str], *, cwd: str, env: dict[str, str] | None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, int(cmd[:4] == ["npm.cmd", "--prefix", project, "audit"]))

    monkeypatch.setattr(ci_gate.shutil, "which", lambda name: "npm.cmd" if name == "npm" else None)
    monkeypatch.setattr(sys, "argv", [ci_gate.__file__])
    monkeypatch.setattr(subprocess, "run", run)
    assert ci_gate.main() == 1


def test_ci_gate_uses_workspace_local_pytest_directories(monkeypatch: MonkeyPatch) -> None:
    """受限 Windows 环境不得要求访问用户级 pytest 临时目录。"""
    from scripts import ci_gate

    captured: list[str] = []

    def capture_run(command: list[str], **_kwargs: object) -> bool:
        captured.extend(command)
        return True

    monkeypatch.setattr(ci_gate, "_run", capture_run)

    assert ci_gate._pytest("tests/") is True
    expected_root = ci_gate.REPO_ROOT / "packaging" / "portable" / "build" / "ci-gate"
    assert expected_root.is_dir()
    basetemp = Path(next(arg.removeprefix("--basetemp=") for arg in captured if arg.startswith("--basetemp=")))
    cache_dir = Path(next(arg.removeprefix("cache_dir=") for arg in captured if arg.startswith("cache_dir=")))
    assert basetemp.name == "pytest"
    assert cache_dir.name == "cache"
    assert basetemp.parent.parent == expected_root
    assert cache_dir.parent == basetemp.parent
    assert not basetemp.parent.exists()


def test_release_gate_uses_workspace_local_pytest_directories(monkeypatch: MonkeyPatch) -> None:
    """本地发布门禁与 CI 门禁必须使用相同的受控临时目录策略。"""
    from scripts import release_gate

    captured: list[str] = []

    def capture_run(command: list[str], **_kwargs: object) -> bool:
        captured.extend(command)
        return True

    monkeypatch.setattr(release_gate, "_run", capture_run)

    assert release_gate._pytest("packaging/portable/tests/") is True
    expected_root = release_gate.REPO_ROOT / "packaging" / "portable" / "build" / "release-gate-local"
    assert expected_root.is_dir()
    basetemp = Path(next(arg.removeprefix("--basetemp=") for arg in captured if arg.startswith("--basetemp=")))
    cache_dir = Path(next(arg.removeprefix("cache_dir=") for arg in captured if arg.startswith("cache_dir=")))
    assert basetemp.name == "pytest"
    assert cache_dir.name == "cache"
    assert basetemp.parent.parent == expected_root
    assert cache_dir.parent == basetemp.parent
    assert not basetemp.parent.exists()


def test_rust_build_uses_current_python_interpreter() -> None:
    """PyO3 构建必须显式使用当前虚拟环境的 Python。"""
    source = (run_ruff.REPO_ROOT / "tools" / "native" / "build_rust.py").read_text(encoding="utf-8")
    assert 'env["PYO3_PYTHON"] = sys.executable' in source
    assert "PYO3_USE_ABI3_FORWARD_COMPATIBILITY" not in source


@pytest.mark.parametrize(
    ("platform", "suffix"),
    [
        ("win32", ".cp312-win_amd64.pyd"),
        ("darwin", ".cpython-312-darwin.so"),
        ("linux", ".cpython-312-x86_64-linux-gnu.so"),
    ],
)
def test_rust_build_uses_exact_windows_platform_match(monkeypatch: MonkeyPatch, platform: str, suffix: str) -> None:
    """darwin 不得因名称包含 win 而被误判为 Windows。"""
    from tools.native import build_rust

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sysconfig, "get_config_var", lambda _: suffix)
    assert build_rust._extension_suffix() == suffix
    monkeypatch.setattr(sysconfig, "get_config_var", lambda _: ".pyd" if platform == "win32" else ".so")
    with pytest.raises(RuntimeError, match="ABI"):
        build_rust._extension_suffix()


@pytest.mark.parametrize("encoded", [False, True])
def test_rust_build_remaps_private_paths_without_splitting_flags(
    monkeypatch: MonkeyPatch, tmp_path: Path, encoded: bool
) -> None:
    from tools.native import build_rust

    user_dir = tmp_path / "user with spaces"
    cargo_dir = tmp_path / "cargo cache"
    repository = tmp_path / "source checkout"
    monkeypatch.setattr(build_rust.Path, "home", lambda: user_dir)
    monkeypatch.setattr(build_rust, "_REPO_ROOT", repository)
    monkeypatch.setenv("CARGO_HOME", str(cargo_dir))
    monkeypatch.setenv("RUSTFLAGS", "-C opt-level=2")
    if encoded:
        monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", '--cfg\x1ffeature="with spaces"')
    else:
        monkeypatch.delenv("CARGO_ENCODED_RUSTFLAGS", raising=False)
    env = build_rust._build_environment()
    flags = env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")
    assert flags[:2] == (["--cfg", 'feature="with spaces"'] if encoded else ["-C", "opt-level=2"])
    assert env["RUSTFLAGS"] == "-C opt-level=2"
    for path, target in ((user_dir, "/build-user"), (cargo_dir, "/cargo"), (repository, "/blc-source")):
        assert f"--remap-path-prefix={path.resolve()}={target}" in flags
    assert env["PYO3_PYTHON"] == sys.executable


@pytest.mark.parametrize("name", ["CARGO_BUILD_RUSTFLAGS", "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUSTFLAGS"])
def test_rust_path_remapping_rejects_implicit_environment_flags(name: str) -> None:
    from tools.native import build_rust

    with pytest.raises(ValueError, match="Pass the complete compiler options"):
        build_rust._inherited_rustflags({name: "-L native=custom"})
    assert build_rust._inherited_rustflags({name: "-L native=custom", "RUSTFLAGS": ""}) == []


@pytest.mark.parametrize("scope", ["source", "ancestor", "cargo_home"])
@pytest.mark.parametrize("filename", ["config", "config.toml"])
@pytest.mark.parametrize("table", ["build", "target.'cfg(windows)'"])
def test_rust_path_remapping_rejects_implicit_cargo_configuration(
    monkeypatch: MonkeyPatch, tmp_path: Path, scope: str, filename: str, table: str
) -> None:
    from tools.native import build_rust

    source = tmp_path / "project" / "rust"
    cargo_home = tmp_path / "cargo"
    monkeypatch.setattr(build_rust, "RUST_SRC", source)
    config_dir = {"source": source / ".cargo", "ancestor": source.parent / ".cargo", "cargo_home": cargo_home}[scope]
    config_dir.mkdir(parents=True)
    (config_dir / filename).write_text(f"[{table}]\nrustflags = ['-L', 'native=custom']\n", encoding="utf-8")
    env = {"CARGO_HOME": str(cargo_home)}
    with pytest.raises(ValueError, match="Pass the complete compiler options"):
        build_rust._inherited_rustflags(env)
    assert build_rust._inherited_rustflags({**env, "CARGO_ENCODED_RUSTFLAGS": "-L\x1fnative=custom"}) == [
        "-L",
        "native=custom",
    ]


def test_rust_path_remapping_uses_cargo_legacy_config_precedence(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    from tools.native import build_rust

    monkeypatch.setattr(build_rust, "RUST_SRC", tmp_path / "rust")
    config_dir = tmp_path / "cargo"
    config_dir.mkdir()
    (config_dir / "config").write_text("[build]\njobs = 1\n", encoding="utf-8")
    (config_dir / "config.toml").write_text("[build]\nrustflags = ['-L', 'native=custom']\n", encoding="utf-8")
    assert build_rust._inherited_rustflags({"CARGO_HOME": str(config_dir)}) == []


def test_rust_path_remapping_checks_relative_cargo_home(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    from tools.native import build_rust

    source = tmp_path / "rust"
    monkeypatch.setattr(build_rust, "RUST_SRC", source)
    config_dir = source / "cargo"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text("[build]\nrustflags = ['-L', 'native=custom']\n", encoding="utf-8")
    assert build_rust._cargo_home({"CARGO_HOME": "cargo"}) == config_dir.resolve()
    with pytest.raises(ValueError, match="Pass the complete compiler options"):
        build_rust._inherited_rustflags({"CARGO_HOME": "cargo"})
    monkeypatch.setenv("CARGO_HOME", "cargo")
    monkeypatch.setenv("RUSTFLAGS", "")
    monkeypatch.delenv("CARGO_ENCODED_RUSTFLAGS", raising=False)
    assert f"--remap-path-prefix={config_dir.resolve()}=/cargo" in build_rust._build_environment()[
        "CARGO_ENCODED_RUSTFLAGS"
    ].split("\x1f")


@pytest.mark.parametrize("include", ['"extra.toml"', '[{ path = "extra.toml", optional = true }]'])
def test_rust_path_remapping_rejects_implicit_included_configuration(
    monkeypatch: MonkeyPatch, tmp_path: Path, include: str
) -> None:
    from tools.native import build_rust

    monkeypatch.setattr(build_rust, "RUST_SRC", tmp_path / "rust")
    config_dir = tmp_path / "cargo"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(f"include = {include}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Pass the complete compiler options"):
        build_rust._inherited_rustflags({"CARGO_HOME": str(config_dir)})


def test_rust_build_reconfigures_console_to_utf8() -> None:
    """Windows runner 的 cp1252 文本流必须能安全输出中文日志。"""
    from tools.native import build_rust

    output = io.BytesIO()
    stream = io.TextIOWrapper(output, encoding="cp1252", errors="strict")
    build_rust._configure_stream_encoding(stream)
    stream.write("Rust 加速模块编译")
    stream.flush()

    assert stream.encoding.lower() == "utf-8"
    assert output.getvalue().decode("utf-8") == "Rust 加速模块编译"


@pytest.mark.parametrize("exit_code", [0, 1])
def test_setuptools_rust_probe_preserves_host_encoding_and_cargo_result(
    monkeypatch: MonkeyPatch, exit_code: int
) -> None:
    from tools.native import build_rust

    def cargo_version(command: list[str], **kwargs: object) -> SimpleNamespace:
        assert command == ["cargo", "--version"]
        return SimpleNamespace(returncode=exit_code, stdout="cargo 1.90", stderr="工具链错误 E42")

    output = io.BytesIO()
    stream = io.TextIOWrapper(output, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(build_rust.subprocess, "run", cargo_version)
    assert build_rust.check_rust() is (exit_code == 0)
    assert stream.encoding == "cp1252"
    assert (b"cargo 1.90" if not exit_code else b"E42") in output.getvalue()


@pytest.mark.parametrize("location", ["default", "relative", "absolute"])
def test_rust_build_streams_cargo_output(monkeypatch: MonkeyPatch, tmp_path: Path, location: str) -> None:
    """Cargo 构建继承控制台输出，不再缓存到进程结束。"""
    from tools.native import build_rust

    rust_source = tmp_path / "rust"
    rust_source.mkdir()
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    target = rust_source / "target"
    if location != "default":
        custom = Path("custom") if location == "relative" else tmp_path / "absolute"
        monkeypatch.setenv("CARGO_TARGET_DIR", str(custom))
        target = rust_source / custom
    release_dir = target / "release"
    release_dir.mkdir(parents=True)
    (rust_source / "Cargo.toml").write_text("[package]\nname='fixture'\n", encoding="utf-8")
    destination_suffix = sysconfig.get_config_var("EXT_SUFFIX")
    (release_dir / "lib_rust_speedups.d").write_text("dependency-list", encoding="utf-8")
    (release_dir / build_rust._library_filename()).write_bytes(b"native")
    target_dir = tmp_path / "accelerators"
    target_dir.mkdir()
    for suffix in (".pyd", ".so", ".another-abi.so"):
        (target_dir / f"_rust_speedups{suffix}").touch()
    legacy = ["_cython_speedups.cp311-win_amd64.pyd", "_c_speedups.abi3.so", "_repeat_speedups.so"]
    for name in [*legacy, "_c_speedups.py", "unrelated.pyd"]:
        (target_dir / name).touch()

    observed_kwargs: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        assert command == ["cargo", "build", "--release", "--locked"]
        observed_kwargs.update(kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(build_rust, "RUST_SRC", rust_source)
    monkeypatch.setattr(build_rust, "TARGET_DIR", target_dir)
    monkeypatch.setattr(build_rust.subprocess, "run", fake_run)

    output = io.BytesIO()
    stream = io.TextIOWrapper(output, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", stream)
    assert build_rust.build() is True
    assert stream.encoding == "cp1252"
    assert b"[OK]" in output.getvalue()
    assert "capture_output" not in observed_kwargs
    assert observed_kwargs["env"]["PYO3_PYTHON"] == sys.executable  # type: ignore[index]
    assert "PYO3_USE_ABI3_FORWARD_COMPATIBILITY" not in observed_kwargs["env"]  # type: ignore[operator]
    assert (target_dir / f"_rust_speedups{destination_suffix}").read_bytes() == b"native"
    assert not (target_dir / "_rust_speedups.pyd").exists()
    assert not (target_dir / "_rust_speedups.so").exists()
    assert (target_dir / "_rust_speedups.another-abi.so").exists()
    assert all(not (target_dir / name).exists() for name in legacy)
    assert (target_dir / "_c_speedups.py").exists()
    assert (target_dir / "unrelated.pyd").exists()


@pytest.mark.parametrize("skip", ["BLC_SKIP_RUST_EXTENSION", "BLC_SKIP_C_EXTENSIONS"])
def test_setup_prunes_stale_native_files_only_in_isolated_output(tmp_path: Path, skip: str) -> None:
    import shutil

    root = run_ruff.REPO_ROOT
    for file in ("setup.py", "app/_source_identity.py", "app/_packaging_identity.py", "tools/native/build_rust.py"):
        target = tmp_path / file
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / file, target)
    stale = [
        "_cython_speedups.cp311-win_amd64.pyd",
        "_repeat_speedups.abi3.so",
        "_c_speedups.so",
        "_rust_speedups.old.pyd",
    ]
    for output in (tmp_path, tmp_path / "stage"):
        dest = output / "app" / "accelerators"
        dest.mkdir(parents=True)
        for filename in (*stale, "unrelated.pyd", "_c_speedups.py"):
            (dest / filename).write_bytes(b"fixture")
    env = {**os.environ, "BLC_SKIP_C_EXTENSIONS": "0", "BLC_SKIP_RUST_EXTENSION": "0", skip: "1"}
    for args in (["--build-lib", "stage"], ["--inplace"]):
        subprocess.run([sys.executable, "setup.py", "build_ext", *args], cwd=tmp_path, env=env, check=True, timeout=60)
    assert {p.name for p in dest.iterdir()} == {"unrelated.pyd", "_c_speedups.py"}
    assert all((tmp_path / "app" / "accelerators" / filename).read_bytes() == b"fixture" for filename in stale)


def test_payload_checksum_gate_requires_exact_files_and_hashes(tmp_path: Path) -> None:
    from scripts.release_gate import _verify_payload_checksums

    items = []
    for name in ("source_payload.zip", "payload_manifest.json"):
        payload = name.encode()
        (tmp_path / name).write_bytes(payload)
        items.append(f"{hashlib.sha256(payload).hexdigest()}  {name}\n")
    checksum = tmp_path / "SHA256SUMS.txt"
    valid = "".join(items)
    checksum.write_text(valid, encoding="utf-8")
    _verify_payload_checksums(tmp_path)
    for text in (
        "",
        items[0],
        items[1],
        valid + items[0],
        valid + "hash  ../outside",
        valid + "hash  SHA256SUMS.txt",
        "x" + valid,
    ):
        checksum.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            _verify_payload_checksums(tmp_path)


def test_windows_payload_jobs_run_on_windows_and_verify_native_modules() -> None:
    """CI 和 Release 必须在 Windows 构建目标平台原生模块。"""
    release_workflow = yaml.safe_load(
        (run_ruff.REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    )
    ci_workflow = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))

    assert release_workflow["jobs"]["build-payload"]["runs-on"] == "windows-latest"
    assert ci_workflow["jobs"]["portable-test"]["runs-on"] == "windows-latest"

    release_source = (run_ruff.REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "Missing Windows native modules" in release_source
    for path in ("dist/payload/payload_manifest.json", "config/version.json"):
        assert f'with open("packaging/portable/{path}", encoding="utf-8")' in release_source
    assert "Foreign native modules in Windows Payload" in release_source
    assert "app/accelerators/_rust_speedups.abi3.pyd" in release_source
    assert "Lite Payload native acceleration OK" in release_source
    assert "Full Bundle stable ABI import failed" in release_source
    assert "Full Bundle native acceleration OK" in release_source


@pytest.mark.parametrize("size", [None, 500_000, 500_001])
def test_release_gates_wheel_on_uncompressed_javascript_size(tmp_path: Path, size: int | None) -> None:
    workflow = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build-sdist"]["steps"]
    [check] = [step for step in steps if step.get("run") == "python scripts/_check_wheel_assets.py dist/*.whl"]
    build = next(i for i, step in enumerate(steps) if "python -m build " in step.get("run", ""))
    upload = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert build < steps.index(check) < upload
    assert "if" not in check and not check.get("continue-on-error", False)
    wheel = tmp_path / "example.whl"
    with ZipFile(wheel, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("app/web/ui/media-auth.js", b"x")
        if size is not None:
            archive.writestr("app/web/ui/assets/entry.js", b"x")
            archive.writestr("app/web/ui/assets/lazy.js", b"x" * size)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(run_ruff.REPO_ROOT / "scripts/_check_wheel_assets.py"), str(wheel)],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    if size == 500_000:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert ("缺少前端" if size is None else "lazy.js 超过 500 kB") in result.stderr


def test_release_runs_portable_suite_on_verified_payload_before_upload() -> None:
    workflow = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build-payload"]["steps"]
    install = next(i for i, step in enumerate(steps) if ".[dev,web]" in step.get("run", ""))
    build = next(i for i, step in enumerate(steps) if "python build_payload.py" in step.get("run", ""))
    verify = next(i for i, step in enumerate(steps) if "Payload contract OK" in step.get("run", ""))
    upload = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/upload-artifact@"))
    [test] = [step for step in steps if "python -m pytest packaging/portable/tests/" in step.get("run", "")]
    assert install < build < verify < steps.index(test) < upload
    assert "--fail-on-skip" in test["run"] and test["env"]["ASR_NO_MODEL_DOWNLOAD"] == "1"
    assert "if" not in test and not test.get("continue-on-error", False)


def test_release_notes_read_tag_only_from_environment() -> None:
    workflow = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    step = next(item for item in workflow["jobs"]["release"]["steps"] if item.get("id") == "changelog")
    assert step["env"]["RELEASE_VERSION"] == "${{ steps.tag.outputs.tag }}"
    assert "${{" not in step["run"]
    assert 'os.environ["RELEASE_VERSION"]' in step["run"]


@pytest.mark.parametrize(
    ("tag", "body"),
    [
        ("v0.2.0", "正式"),
        ("v0.2.0-Alpha", "系列"),
        ("v0.2.0.4-Alpha", "修订"),
        ("v0.2.0.4-RC.1", "候选"),
        ("v0.2.0.4-Beta", None),
        ("v0.2.0.5-Alpha", None),
    ],
)
def test_release_notes_select_exact_tag_or_fail(tmp_path: Path, tag: str, body: str | None) -> None:
    workflow = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    step = next(item for item in workflow["jobs"]["release"]["steps"] if item.get("id") == "changelog")
    code = step["run"].split("'PYEOF'\n", 1)[1].split("\nPYEOF", 1)[0]
    (tmp_path / "CHANGELOG.md").write_text(
        "## V0.2.0.40 Alpha\n其他\n## V0.2.0.4 Alpha\n修订\n## V0.2.0.4 RC.1\n候选\n"
        "## V0.2.0 Alpha (2026-11-01)\n系列\n## V0.2.0.5 Alpha\n一\n## V0.2.0.5 Alpha\n二\n"
        "## V0.2.0\n正式\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        env={**os.environ, "RELEASE_VERSION": tag},
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    if body is None:
        assert result.returncode != 0 and "expected exactly one section" in result.stderr
        assert not result.stdout
    else:
        assert result.returncode == 0, result.stderr
        heading, actual = result.stdout.strip().splitlines()
        assert heading.removesuffix(" (2026-11-01)") == "## V" + tag[1:].replace("-", " ")
        assert actual == body


def test_release_full_suite_budget_preserves_required_checks() -> None:
    workflow = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["test"]
    step = next(step for step in job["steps"] if step.get("name") == "Run pytest")

    assert job["runs-on"] == "ubuntu-latest"
    assert job["needs"] == "validate-tag"
    assert step["timeout-minutes"] == 45
    assert step["run"] == "python -m pytest tests/ -v --tb=short --fail-on-skip --durations=15"
    assert step["env"]["ASR_NO_MODEL_DOWNLOAD"] == "1"
    for scope in (job, step):
        assert "if" not in scope and not scope.get("continue-on-error", False)
    for name in ("build-sdist", "build-payload"):
        assert workflow["jobs"][name]["needs"] == "test"


def test_macos_coverage_timeout_has_runtime_headroom() -> None:
    """macOS 全量覆盖测试必须为正常运行波动保留足够余量。"""
    ci_workflow = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = ci_workflow["jobs"]["test-macos"]
    steps = job["steps"]
    coverage_step = next(
        step
        for step in steps
        if step.get("run") == 'python scripts/run_coverage.py 2>&1 | tee "$RUNNER_TEMP/pytest-output-suite.log"'
    )

    assert coverage_step["timeout-minutes"] >= 90
    assert job["timeout-minutes"] >= coverage_step["timeout-minutes"] + 30


@pytest.mark.parametrize(("workflow", "job"), [("ci.yml", "audit"), ("release.yml", "test")])
def test_npm_audits_block_ci_and_release(workflow: str, job: str) -> None:
    spec = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))
    steps = spec["jobs"][job]["steps"]
    setup = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/setup-node@"))
    assert str(steps[setup]["with"]["node-version"]) == "24"
    for project in ("frontend", "docs"):
        command = f"npm --prefix {project} audit --include=dev --audit-level=low"
        [audit] = [step for step in steps if step.get("run") == command]
        assert steps.index(audit) > setup
        assert "if" not in audit and not audit.get("continue-on-error", False)


def test_release_gate_audits_portable_runtime_locks() -> None:
    source = (run_ruff.REPO_ROOT / "scripts" / "release_gate.py").read_text(encoding="utf-8")

    assert '"scripts/audit_portable_runtime_locks.py"' in source

    workflow = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["test"]["steps"]
    [audit] = [step for step in steps if step.get("run") == "python scripts/audit_portable_runtime_locks.py"]
    install = next(i for i, step in enumerate(steps) if ".[dev,web]" in step.get("run", ""))
    full = next(i for i, step in enumerate(steps) if step.get("run") == "python scripts/release_audit.py")
    assert install < steps.index(audit) < full
    assert "if" not in audit and not audit.get("continue-on-error", False)


@pytest.mark.parametrize(("workflow", "job"), [("release.yml", "build-sdist"), ("ci.yml", "lint")])
def test_source_manifest_job_installs_declared_backend(workflow: str, job: str) -> None:
    """禁用构建隔离的 source manifest 校验必须显式预装声明的 setuptools 构建后端。"""
    spec = yaml.safe_load((run_ruff.REPO_ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))
    steps = spec["jobs"][job]["steps"]
    install_step = next(
        step for step in steps if "pip install" in step.get("run", "") and "check-manifest" in step["run"]
    )
    validate = next(step for step in steps if step.get("name") == "Validate source manifest")

    assert steps.index(install_step) < steps.index(validate)
    assert not validate.get("continue-on-error", False)
    assert '"setuptools>=84.2.1"' in install_step["run"]
    assert "Cython" not in install_step["run"]
    assert "--no-build-isolation" in validate["run"]


def test_direct_setup_builds_install_declared_backend_requirements() -> None:
    """Direct setup.py calls must not depend on a runner's ambient setuptools."""
    matched_commands: list[str] = []
    for workflow_name in ("ci.yml", "release.yml"):
        workflow = yaml.safe_load(
            (run_ruff.REPO_ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
        )
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                command = step.get("run", "")
                if "python setup.py build_ext --inplace" in command:
                    matched_commands.append(command)
                    assert '"setuptools>=84.2.1"' in command
                    assert "Cython" not in command

    assert len(matched_commands) == 2


def test_windows_native_extension_compiles_utf8_and_deterministic_link() -> None:
    """Windows 原生扩展与静态链接的 libsais 必须按 UTF-8 编译并启用确定性链接。"""
    rust_build_rs = (run_ruff.REPO_ROOT / "tools" / "native" / "rust" / "build.rs").read_text(encoding="utf-8")
    build_rust_py = (run_ruff.REPO_ROOT / "tools" / "native" / "build_rust.py").read_text(encoding="utf-8")
    assert '"/utf-8"' in rust_build_rs
    assert "cargo:rustc-cdylib-link-arg=/Brepro" in rust_build_rs
    assert rust_build_rs.index("CARGO_CFG_TARGET_ARCH") < rust_build_rs.index('Command::new("cl.exe")')
    assert 'env::var("VSCMD_ARG_TGT_ARCH")' in rust_build_rs
    assert "eq_ignore_ascii_case(arch)" in rust_build_rs
    assert '["cl.exe", "lib.exe"]' in rust_build_rs
    assert '"-utf8"' in rust_build_rs and '"vcvarsarm64.bat"' in rust_build_rs
    batch = rust_build_rs.split("let script = concat!(", 1)[1].split(");", 1)[0]
    assert batch.isascii()
    assert ".current_dir(out_dir)" not in rust_build_rs
    assert ".current_dir(&build)" in rust_build_rs
    assert r'OsString::from("\"")' in rust_build_rs
    assert "batch_command.push(std::path::absolute(&batch)" in rust_build_rs
    assert r'batch_command.push("\"")' in rust_build_rs
    assert 'env("BLC_BATCH", batch_command)' in rust_build_rs
    assert '"/v:off", "/c", "%BLC_BATCH%"' in rust_build_rs
    for key in ("VCVARS", "INC", "SRC", "OBJ", "LIB"):
        assert f"%BLC_{key}%" in batch and f'.env("BLC_{key}",' in rust_build_rs
    for target, arch, script in (
        ("x86_64", "x64", "vcvars64"),
        ("x86", "x86", "vcvars32"),
        ("aarch64", "arm64", "vcvarsamd64_arm64"),
    ):
        assert f'"{target}" => ("{arch}", "{script}.bat")' in rust_build_rs
    assert "--remap-path-prefix=" in build_rust_py


def test_release_gate_rejects_stale_payload_after_build_failure(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    """Payload 构建失败后不得继续把已有旧产物报告为有效。"""
    from scripts import release_gate

    monkeypatch.setattr(release_gate, "_run", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(release_gate, "_pytest", lambda *_args, **_kwargs: False)

    assert release_gate.main() == 1
    assert "Payload 构建失败；拒绝校验已有产物" in capsys.readouterr().out


@pytest.mark.parametrize(
    "platform,name",
    [("win32", "_rust_speedups.dll"), ("darwin", "lib_rust_speedups.dylib"), ("linux", "lib_rust_speedups.so")],
)
def test_rust_library_name_never_matches_dependency_manifest(platform: str, name: str) -> None:
    from tools.native import build_rust

    assert build_rust._library_filename(platform) == name
