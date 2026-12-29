"""覆盖率门禁必须同时反映测试结果与覆盖率结果。"""

from __future__ import annotations

import contextlib
import io
from typing import TYPE_CHECKING

import pytest
import yaml
from coverage import CoverageData

import conftest as release_pytest
from scripts import run_coverage

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Literal

    from pytest import MonkeyPatch


def test_coverage_reports_only_the_runtime_accepted_extension(monkeypatch: MonkeyPatch) -> None:
    from app.accelerators import dispatcher

    monkeypatch.setenv("BLC_SKIP_C_EXTENSIONS", "1")
    assert run_coverage.check_native_extension()[0] is False
    monkeypatch.delenv("BLC_SKIP_C_EXTENSIONS")
    loaded, description = run_coverage.check_native_extension()
    assert loaded == (dispatcher.get_backend() == "Rust")
    if loaded:
        assert dispatcher.get_native_abi_info()["artifact_name"] in description


def test_main_fails_when_pytest_fails_even_if_coverage_passes(monkeypatch) -> None:
    monkeypatch.setattr(run_coverage, "check_native_extension", lambda: (True, "loaded"))
    monkeypatch.setattr(run_coverage, "run_pytest", lambda **kwargs: 2)
    monkeypatch.setattr(
        run_coverage,
        "parse_coverage_xml",
        lambda: {"statements": 100, "covered": 60, "missed": 40, "percentage": 60.0},
    )

    assert run_coverage.main() == 2


def test_run_pytest_preserves_whisper_default(monkeypatch) -> None:
    captured_env: dict[str, str] = {}
    captured_cmd: list[str] = []

    class Completed:
        returncode = 0

    def fake_run(command: list[str], **kwargs: object) -> Completed:
        captured_cmd.extend(command)
        captured_env.update(kwargs["env"])
        return Completed()

    monkeypatch.delenv("WHISPER_MODEL", raising=False)
    monkeypatch.setenv("PYTEST_ADDOPTS", "--timeout=120")
    monkeypatch.setattr(run_coverage.subprocess, "run", fake_run)

    assert run_coverage.run_pytest() == 0
    assert captured_env["ASR_NO_MODEL_DOWNLOAD"] == "1"
    assert captured_env["PYTEST_ADDOPTS"] == "--timeout=120"
    assert "WHISPER_MODEL" not in captured_env
    assert "--fail-on-skip" in captured_cmd


def test_main_output_is_safe_for_windows_legacy_console(monkeypatch) -> None:
    """CI diagnostics must be printable by the Windows cp1252 console."""
    monkeypatch.setattr(
        run_coverage,
        "check_native_extension",
        lambda: (False, "NOT FOUND - C extension not compiled"),
    )
    monkeypatch.setattr(run_coverage, "run_pytest", lambda **kwargs: 0)
    monkeypatch.setattr(
        run_coverage,
        "parse_coverage_xml",
        lambda: {"statements": 100, "covered": 60, "missed": 40, "percentage": 60.0},
    )
    output = io.BytesIO()
    console = io.TextIOWrapper(output, encoding="cp1252", errors="strict")

    with contextlib.redirect_stdout(console):
        assert run_coverage.main() == 0

    console.flush()
    assert b"additional lines needed" in output.getvalue()


def test_application_partition_keeps_coverage_and_required_distribution_step(monkeypatch: MonkeyPatch) -> None:
    commands: list[list[str]] = []

    def execute(command: list[str], **kwargs: object) -> run_coverage.subprocess.CompletedProcess[str]:
        commands.append(command)
        return run_coverage.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(run_coverage.subprocess, "run", execute)
    assert run_coverage.run_pytest() == 0
    assert run_coverage.run_pytest(application_only=True) == 0
    assert not any(item.startswith("--ignore") for item in commands[0])
    assert commands[1] == commands[0] + ["--ignore=tests/integration/test_wheel_frontend.py"]
    assert "--fail-on-skip" in commands[1] and "--cov-fail-under=50" in commands[1]
    workflow = yaml.safe_load((run_coverage.REPO_ROOT / ".github/workflows/ci.yml").read_text("utf-8"))
    steps = workflow["jobs"]["test"]["steps"]
    distribution = next(step for step in steps if "test_wheel_frontend.py" in step.get("run", ""))
    coverage = next(step for step in steps if "run_coverage.py" in step.get("run", ""))
    assert steps.index(distribution) < steps.index(coverage)
    assert "--fail-on-skip" in distribution["run"]
    assert "--application-only" in coverage["run"]
    for step in (distribution, coverage):
        assert "if" not in step and not step.get("continue-on-error", False)
    assert distribution["timeout-minutes"] == 15
    assert coverage["timeout-minutes"] == 40
    assert coverage["env"]["PYTEST_ADDOPTS"] == "--timeout=120"
    report = next(step for step in steps if step.get("name") == "Upload coverage report")
    assert steps.index(coverage) < steps.index(report)
    assert report["if"] == "always()"
    assert report["with"]["path"] == "coverage.xml"
    assert report["with"]["if-no-files-found"] == "error"
    assert not report.get("continue-on-error", False)
    for scope in (workflow, workflow["jobs"]["test"], workflow["jobs"]["test-macos"], distribution):
        assert "PYTEST_ADDOPTS" not in scope.get("env", {})
    macos_coverage = next(
        step for step in workflow["jobs"]["test-macos"]["steps"] if "run_coverage.py" in step.get("run", "")
    )
    assert "PYTEST_ADDOPTS" not in macos_coverage["env"]
    assert macos_coverage["timeout-minutes"] == 90


@pytest.mark.parametrize("job", ["test", "test-macos"])
def test_coverage_failure_artifacts_match_pytest_output(job: str) -> None:
    workflow = yaml.safe_load((run_coverage.REPO_ROOT / ".github/workflows/ci.yml").read_text("utf-8"))
    steps = workflow["jobs"][job]["steps"]
    upload = next(step for step in steps if step.get("name") == "Upload pytest output on failure")
    assert upload["if"] == "failure()"
    assert upload["with"]["path"].strip() == "${{ runner.temp }}/pytest-output-*.log"
    for step in steps:
        command = step.get("run", "")
        if "-m pytest " in command or "scripts/run_coverage.py" in command:
            assert step["shell"] == "bash"
            assert '2>&1 | tee "$RUNNER_TEMP/pytest-output-' in command
            assert command.endswith('.log"')


@pytest.mark.parametrize("platform", ["Windows", "Linux", "macOS"])
def test_coverage_reuses_only_completed_platform_tests(platform: str, tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    workflow = yaml.safe_load((run_coverage.REPO_ROOT / ".github/workflows/ci.yml").read_text("utf-8"))
    job = "test-macos" if platform == "macOS" else "test"
    steps = workflow["jobs"][job]["steps"]
    preflight = next(step for step in steps if f"--context={platform} " in step.get("run", ""))
    suite = next(step for step in steps if "scripts/run_coverage.py" in step.get("run", ""))
    assert steps.index(preflight) < steps.index(suite)
    assert not preflight.get("continue-on-error", False)
    assert "--fail-on-skip" in preflight["run"]
    assert suite["env"]["BLC_CI_PREFLIGHT"] == "${{ runner.os }}"
    if job == "test":
        assert preflight["if"] == f"runner.os == '{platform}'"
    else:
        assert "if" not in preflight

    monkeypatch.setattr(run_coverage, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("COVERAGE_FILE", raising=False)
    with pytest.raises(RuntimeError, match="preflight coverage"):
        run_coverage._preflight_options(platform)
    data = CoverageData(basename=str(tmp_path / ".coverage"))
    data.set_context(platform)
    data.add_lines({"app/cli.py": {1}})
    data.write()
    paths = [part for part in preflight["run"].split() if part.startswith("tests/")]
    assert paths
    if job == "test":
        unit = next(step for step in steps if "-m pytest tests/unit " in step.get("run", ""))
        assert steps.index(preflight) < steps.index(unit) < steps.index(suite)
        assert "if" not in unit and not unit.get("continue-on-error", False)
        assert unit["timeout-minutes"] == 30
        assert "--append --context=unit-${{ runner.os }}" in unit["run"]
        assert "--timeout=120 --fail-on-skip" in unit["run"]
        assert "pytest-output-unit.log" in unit["run"]
        assert "--ignore" not in unit["run"]
        assert unit["run"].count("tests/unit") == 1
        with pytest.raises(RuntimeError, match="preflight coverage"):
            run_coverage._preflight_options(platform)
        data.set_context(f"unit-{platform}")
        data.add_lines({"app/cli.py": {2}})
        data.write()
        paths.append("tests/unit")
    assert run_coverage._preflight_options(platform) == ["--cov-append", *(f"--ignore={path}" for path in paths)]
    with pytest.raises(RuntimeError, match="preflight coverage"):
        run_coverage._preflight_options("Linux" if platform == "Windows" else "Windows")
    data.set_context("stale")
    data.add_lines({"app/cli.py": {3}})
    data.write()
    with pytest.raises(RuntimeError, match="preflight coverage"):
        run_coverage._preflight_options(platform)


@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
def test_ci_reports_failure_before_session_finish(
    phase: Literal["setup", "call", "teardown"], capsys: pytest.CaptureFixture[str], monkeypatch: MonkeyPatch
) -> None:
    report = pytest.TestReport(
        nodeid="tests/test_capture.py::test_write[open]",
        location=("tests/test_capture.py", 1, "test_write"),
        keywords={},
        outcome="failed",
        longrepr="AssertionError: missing record",
        when=phase,
    )
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    release_pytest.pytest_runtest_logreport(report)
    assert not capsys.readouterr().out
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    release_pytest.pytest_runtest_logreport(report)
    output = capsys.readouterr().out
    assert report.nodeid in output and phase in output and report.longreprtext in output


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8"])
def test_ci_failure_is_flushed_even_on_legacy_streams(encoding: str, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    report = pytest.TestReport(
        nodeid="tests/test_capture.py::test_write[审批]",
        location=("tests/test_capture.py", 1, "test_write"),
        keywords={},
        outcome="failed",
        longrepr="AssertionError: 自动批准已失效 🔎",
        when="call",
    )
    output = io.BytesIO()
    with io.TextIOWrapper(output, encoding=encoding, errors="strict", newline="\n") as console:
        with contextlib.redirect_stdout(console):
            release_pytest.pytest_runtest_logreport(report)
        expected = f"\nFAILED {report.nodeid} (call)\n{report.longreprtext}\n"
        assert output.getvalue() == expected.encode(encoding, errors="backslashreplace")
    assert report.failed
