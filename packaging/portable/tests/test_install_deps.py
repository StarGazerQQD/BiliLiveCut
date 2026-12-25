"""依赖安装测试 — lock 选择、资源路径、失败语义。"""

from __future__ import annotations

import json
import os
import subprocess as _sp
import sys
from pathlib import Path

import pytest

_portable_dir = Path(__file__).resolve().parent.parent  # portable/
_src_dir = _portable_dir / "src"
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))

_lock_dir = _portable_dir / "locks"


@pytest.mark.parametrize("abi", ["py311", "py312"])
def test_find_lock_for_supported_abi(abi: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from blc_portable.launcher.main import _find_lock_file  # noqa: E402

    orig = _sp.run

    def _fake(args: list[str], **kwargs: object) -> _sp.CompletedProcess[str]:
        if "print(f'py" in str(args):
            return _sp.CompletedProcess(args, 0, stdout=f"{abi}\n", stderr="")
        return orig(args, **kwargs)

    monkeypatch.setattr(_sp, "run", _fake)
    lock_file = _find_lock_file(Path(sys.executable))
    assert lock_file.is_file()
    assert lock_file.name == f"requirements-runtime-{abi}-win-x64.lock"


def test_find_lock_unsupported_abi_raises() -> None:
    """Calling with ABI py39 must raise RuntimeError."""
    from blc_portable.launcher.main import _find_lock_file  # noqa: E402

    orig = _sp.run

    def _fake(args, **kwargs):
        if "print(f'py" in str(args):
            return _sp.CompletedProcess(args, 0, stdout="py39\n", stderr="")
        return orig(args, **kwargs)

    _sp.run = _fake
    try:
        with pytest.raises(RuntimeError, match="Lock file not found"):
            _find_lock_file(Path(sys.executable))
    finally:
        _sp.run = orig


def test_install_dep_callable() -> None:
    """install_dependencies must be importable and callable."""
    from blc_portable.launcher.main import install_dependencies  # noqa: E402

    assert callable(install_dependencies)


def test_install_dependencies_recognizes_strict_hash_lock_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installed hashed requirement must not trigger a redundant reinstall."""
    from blc_portable.launcher import main  # noqa: E402

    lock_file = tmp_path / "requirements-runtime-py312-win-x64.lock"
    lock_file.write_text(
        "pip==26.2 --hash=sha256:" + "0" * 64 + "  # pip.whl\n"
        "pydantic-settings==2.14.2 --hash=sha256:" + "0" * 64 + "  # wheel.whl\n",
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def _fake_run(args: list[str], **kwargs: object) -> _sp.CompletedProcess[str]:
        calls.append(args)
        if args[-3:] == ["pip", "list", "--format=json"]:
            return _sp.CompletedProcess(
                args,
                0,
                stdout=json.dumps(
                    [{"name": "pip", "version": "26.2"}, {"name": "Pydantic_Settings", "version": "2.14.2"}]
                ),
                stderr="",
            )
        return _sp.CompletedProcess(args, 0, stdout="import OK\n", stderr="")

    monkeypatch.setattr(main, "_find_lock_file", lambda _python: lock_file)
    monkeypatch.setattr(main.subprocess, "run", _fake_run)
    monkeypatch.setattr(main, "_run_setup", _fake_run)

    main.install_dependencies(Path(sys.executable), tmp_path)

    assert not any("install" in args for args in calls)
    assert any(args[-3:] == ["pip", "list", "--format=json"] for args in calls)
    assert any("import playwright" in arg for args in calls for arg in args)
    assert any("import openai" in arg for args in calls for arg in args)


@pytest.mark.parametrize("embedded", [True, False], ids=["shared-bootstrap", "legacy-wheelhouse"])
def test_install_dependencies_auto_uses_full_bundle_wheelhouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: bool
) -> None:
    """Full Bundle must use app_root/vendor/wheels without an environment flag."""
    from blc_portable.launcher import main  # noqa: E402

    lock_file = tmp_path / "requirements-runtime-py312-win-x64.lock"
    lock_file.write_text("demo==1.0 --hash=sha256:" + "0" * 64 + "  # demo-1.0-py3-none-any.whl\n")
    wheelhouse = tmp_path / "vendor" / "wheels"
    wheelhouse.mkdir(parents=True)
    (wheelhouse / "demo-1.0-py3-none-any.whl").write_bytes(b"fixture")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    bootstrap = tmp_path / "bootstrap-wheels"
    if embedded:
        bootstrap.mkdir()
        (bootstrap / "shared-1-py3-none-any.whl").write_bytes(b"fixture")
    calls: list[list[str]] = []

    def _fake_run(args: list[str], **_kwargs: object) -> _sp.CompletedProcess[str]:
        calls.append(args)
        if args[-3:] == ["pip", "list", "--format=json"]:
            return _sp.CompletedProcess(args, 0, stdout="[]", stderr="")
        return _sp.CompletedProcess(args, 0, stdout="[]", stderr="")

    monkeypatch.delenv("PIP_NO_INDEX", raising=False)
    monkeypatch.setattr(main, "_find_lock_file", lambda _python: lock_file)
    monkeypatch.setattr(main.subprocess, "run", _fake_run)
    monkeypatch.setattr(main, "_run_setup", _fake_run)

    main.install_dependencies(Path(sys.executable), tmp_path)

    install_call = next(args for args in calls if "install" in args)
    assert "--require-hashes" in install_call
    assert "--no-index" in install_call
    locations = [install_call[i + 1] for i, arg in enumerate(install_call) if arg == "--find-links"]
    assert locations == ([str(wheelhouse), str(bootstrap)] if embedded else [str(wheelhouse)])
    assert not any("aliyun" in arg or "tsinghua" in arg for arg in install_call)
    assert any("import playwright" in arg for args in calls for arg in args)
    assert any("import openai" in arg for args in calls for arg in args)


def test_lite_online_install_uses_embedded_bootstrap_wheels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lite must combine audited embedded wheels with binary-only index downloads."""
    from blc_portable.launcher import main  # noqa: E402

    lock_file = tmp_path / "requirements-runtime-py312-win-x64.lock"
    lock_file.write_text("demo==1.0 --hash=sha256:" + "0" * 64 + "  # demo-1.0-py3-none-any.whl\n")
    bootstrap = tmp_path / "bootstrap-wheels"
    bootstrap.mkdir()
    (bootstrap / "demo-1.0-py3-none-any.whl").write_bytes(b"fixture")
    calls: list[list[str]] = []

    def _fake_run(args: list[str], **_kwargs: object) -> _sp.CompletedProcess[str]:
        calls.append(args)
        return _sp.CompletedProcess(args, 0, stdout="[]", stderr="")

    monkeypatch.delenv("PIP_NO_INDEX", raising=False)
    monkeypatch.setattr(main, "_find_lock_file", lambda _python: lock_file)
    monkeypatch.setattr(main, "_find_bootstrap_wheelhouse", lambda: bootstrap)
    monkeypatch.setattr(main.subprocess, "run", _fake_run)
    monkeypatch.setattr(main, "_run_setup", _fake_run)

    main.install_dependencies(Path(sys.executable), tmp_path)

    install_call = next(args for args in calls if "install" in args)
    assert "--require-hashes" in install_call
    assert "--only-binary=:all:" in install_call
    assert "--no-index" not in install_call
    assert install_call[install_call.index("--find-links") + 1] == str(bootstrap)


def test_lite_online_install_rejects_missing_bootstrap_wheels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lite must fail closed instead of accepting source archives with different hashes."""
    from blc_portable.launcher import main  # noqa: E402

    lock_file = tmp_path / "requirements-runtime-py312-win-x64.lock"
    lock_file.write_text("demo==1.0 --hash=sha256:" + "0" * 64 + "  # demo-1.0-py3-none-any.whl\n")

    def _fake_run(args: list[str], **_kwargs: object) -> _sp.CompletedProcess[str]:
        assert args[-3:] == ["pip", "list", "--format=json"]
        return _sp.CompletedProcess(args, 0, stdout="[]", stderr="")

    monkeypatch.delenv("PIP_NO_INDEX", raising=False)
    monkeypatch.setattr(main, "_find_lock_file", lambda _python: lock_file)
    monkeypatch.setattr(main, "_find_bootstrap_wheelhouse", lambda: None)
    monkeypatch.setattr(main, "_run_setup", _fake_run)

    with pytest.raises(RuntimeError, match="bootstrap wheelhouse is missing"):
        main.install_dependencies(Path(sys.executable), tmp_path)


def test_app_cli_smoke_uses_installed_runtime_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """app.cli smoke must resolve from the installed Runtime, not the checkout."""
    from blc_portable.launcher import main  # noqa: E402

    source_dir = tmp_path / "runtime" / "releases" / "release-id"
    cli_path = source_dir / "app" / "cli.py"
    cli_path.parent.mkdir(parents=True)
    cli_path.write_text("app = object()\n", encoding="utf-8")
    calls: list[tuple[list[str], dict[str, object]]] = []

    def _fake_run(args: list[str], **kwargs: object) -> _sp.CompletedProcess[str]:
        calls.append((args, kwargs))
        return _sp.CompletedProcess(args, 0, stdout="  ok: app.cli\n", stderr="")

    monkeypatch.setenv("PYTHONPATH", "ambient-checkout")
    monkeypatch.setenv("PYTHONHOME", "ambient-home")
    monkeypatch.setattr(main.subprocess, "run", _fake_run)

    main._run_import_smoke(Path(sys.executable), "app.cli", source_dir)

    args, kwargs = calls[0]
    assert "import app.cli" in args[-1]
    assert kwargs["cwd"] == str(source_dir.resolve())
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert env["PYTHONPATH"] == str(source_dir.resolve())
    assert "PYTHONHOME" not in env
    assert env["PYTHONNOUSERSITE"] == "1"
    assert kwargs["text"] is True


def test_managed_python_ignores_ambient_import_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blc_portable.launcher import main

    (tmp_path / "json.py").write_text("raise RuntimeError('ambient module loaded')\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "missing-python"))
    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "user-site"))
    parent = os.environ.copy()

    inspected = main._inspect_python((sys.executable,))
    assert inspected is not None
    assert inspected[1] == sys.version_info[:2]
    main._run_import_smoke(Path(sys.executable), "json")
    assert dict(os.environ) == parent


def test_dependency_processes_isolate_python_but_preserve_install_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blc_portable.launcher import main

    lock_file = tmp_path / "requirements.lock"
    lock_file.write_text("demo==1.0 --hash=sha256:" + "0" * 64 + "\n", encoding="utf-8")
    wheelhouse = tmp_path / "vendor" / "wheels"
    wheelhouse.mkdir(parents=True)
    (wheelhouse / "demo.whl").write_bytes(b"fixture")
    calls: list[list[str]] = []

    def run(args: list[str], **kwargs: object) -> _sp.CompletedProcess[str]:
        calls.append(args)
        env = kwargs["env"]
        assert isinstance(env, dict)
        assert not {"PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"}.intersection(env)
        assert env["PYTHONNOUSERSITE"] == "1"
        assert env["PIP_NO_INDEX"] == "1"
        assert env["PIP_INDEX_URL"] == "https://mirror.example/simple"
        assert env["BLC_OFFLINE"] == "1"
        return _sp.CompletedProcess(args, 0, stdout="[]", stderr="")

    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"):
        monkeypatch.setenv(name, "ambient-root")
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_INDEX_URL", "https://mirror.example/simple")
    monkeypatch.setenv("BLC_OFFLINE", "1")
    monkeypatch.setattr(main, "_find_lock_file", lambda _python: lock_file)
    monkeypatch.setattr(main.subprocess, "run", run)
    monkeypatch.setattr(main, "_run_setup", run)

    main.install_dependencies(Path(sys.executable), tmp_path)
    main._run_dependency_preflight(Path(sys.executable))
    assert any(args[-3:] == ["pip", "list", "--format=json"] for args in calls)
    assert any("install" in args for args in calls)
    assert any("import huggingface_hub" in args[-1] for args in calls)


def test_lock_probe_failure_preserves_child_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from blc_portable.launcher import main

    def fail(args: list[str], **kwargs: object) -> _sp.CompletedProcess[str]:
        assert kwargs["check"] is True
        raise _sp.CalledProcessError(7, args, stderr="ImportError: broken Python runtime")

    monkeypatch.setattr(main.subprocess, "run", fail)
    with pytest.raises(_sp.CalledProcessError) as caught:
        main._find_lock_file(Path(sys.executable))
    assert caught.value.returncode == 7
    assert caught.value.stderr == "ImportError: broken Python runtime"


def test_import_smoke_reports_original_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Launcher errors must include the captured Python import failure."""
    from blc_portable.launcher import main  # noqa: E402

    source_dir = tmp_path / "runtime-source"
    cli_path = source_dir / "app" / "cli.py"
    cli_path.parent.mkdir(parents=True)
    cli_path.write_text("app = object()\n", encoding="utf-8")

    def _fail(args: list[str], **_kwargs: object) -> _sp.CompletedProcess[str]:
        raise _sp.CalledProcessError(
            1,
            args,
            output="",
            stderr="ModuleNotFoundError: No module named 'app'",
        )

    monkeypatch.setattr(main.subprocess, "run", _fail)

    with pytest.raises(RuntimeError, match="ModuleNotFoundError: No module named 'app'") as exc_info:
        main._run_import_smoke(Path(sys.executable), "app.cli", source_dir)

    assert isinstance(exc_info.value.__cause__, _sp.CalledProcessError)


def test_import_smoke_timeout_keeps_safe_stderr_without_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from blc_portable.launcher import main

    def timeout(args: list[str], **kwargs: object) -> _sp.CompletedProcess[str]:
        raise _sp.TimeoutExpired(
            ["python", "private-argument"], 30, stderr="ImportError: native ABI mismatch token=private-token"
        )

    monkeypatch.setattr(main.subprocess, "run", timeout)
    with pytest.raises(RuntimeError) as caught:
        main._run_import_smoke(Path(sys.executable), "numpy")
    assert "ImportError: native ABI mismatch" in str(caught.value)
    assert "private-" not in str(caught.value)


def test_dependency_preflight_checks_model_sdks_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python ABI and both model SDKs are checked by one managed-interpreter process."""
    from blc_portable.launcher import main  # noqa: E402

    calls: list[list[str]] = []

    def _fake_run(args: list[str], **_kwargs: object) -> _sp.CompletedProcess[str]:
        calls.append(args)
        return _sp.CompletedProcess(args, 0, stdout="Python 3.12; 9 modules\n", stderr="")

    monkeypatch.setattr(main.subprocess, "run", _fake_run)

    main._run_dependency_preflight(Path(sys.executable))

    assert len(calls) == 1
    script = calls[0][-1]
    assert "import huggingface_hub" in script
    assert "import modelscope" in script
    assert "import psutil" in script
    assert "psutil.virtual_memory().total > 0" in script
    assert "unsupported Python" in script


def test_dependency_preflight_reports_interpreter_streams_and_root_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed preflight produces one actionable top-level diagnostic."""
    from blc_portable.launcher import main  # noqa: E402

    interpreter = Path("C:/portable/.venv/Scripts/python.exe")

    def _fake_run(args: list[str], **_kwargs: object) -> _sp.CompletedProcess[str]:
        return _sp.CompletedProcess(
            args,
            7,
            stdout="probe-started",
            stderr="ModuleNotFoundError: No module named 'modelscope'",
        )

    monkeypatch.setattr(main.subprocess, "run", _fake_run)

    with pytest.raises(RuntimeError) as exc_info:
        main._run_dependency_preflight(interpreter)

    message = str(exc_info.value)
    assert f"Interpreter: {interpreter}" in message
    assert "Return code: 7" in message
    assert "stdout:\nprobe-started" in message
    assert "stderr:\nModuleNotFoundError" in message
    assert "Root exception: child preflight exited with code 7" in message


def test_install_dependencies_rejects_full_bundle_without_wheelhouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete Full Bundle must fail closed instead of using a package index."""
    from blc_portable.launcher import main  # noqa: E402

    lock_file = tmp_path / "requirements-runtime-py312-win-x64.lock"
    lock_file.write_text("demo==1.0 --hash=sha256:" + "0" * 64 + "  # demo-1.0-py3-none-any.whl\n")
    portable_python = tmp_path / "portable-python" / "python.exe"
    portable_python.parent.mkdir(parents=True)
    portable_python.write_bytes(b"fixture")

    def _fake_run(args: list[str], **_kwargs: object) -> _sp.CompletedProcess[str]:
        assert args[-3:] == ["pip", "list", "--format=json"]
        return _sp.CompletedProcess(args, 0, stdout="[]", stderr="")

    monkeypatch.delenv("PIP_NO_INDEX", raising=False)
    monkeypatch.setattr(main, "_find_lock_file", lambda _python: lock_file)
    monkeypatch.setattr(main, "_run_setup", _fake_run)

    with pytest.raises(RuntimeError, match="wheelhouse is missing or empty"):
        main.install_dependencies(Path(sys.executable), tmp_path)


def test_setup_reports_elapsed_without_replaying_pip_output(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from blc_portable.launcher import main

    monkeypatch.setattr(main, "_SETUP_PROGRESS_SECONDS", 0.05)
    code = "import time,sys;print('private',flush=True);time.sleep(0.3);print('done',file=sys.stderr)"
    result = main._run_setup([sys.executable, "-c", code], env=dict(os.environ), timeout=10, stage="安装依赖")
    assert result.stdout.strip() == "private" and result.stderr.strip() == "done"
    progress = capsys.readouterr().out
    assert progress.count("安装依赖，已用") >= 2 and "超时上限 10 秒" in progress
    assert "private" not in progress and "done" not in progress
    with pytest.raises(_sp.TimeoutExpired) as error:
        main._run_setup(
            [sys.executable, "-c", "import time;time.sleep(5)"], env=dict(os.environ), timeout=0.2, stage="安装依赖"
        )
    assert error.value.timeout == 0.2


def test_setup_timeout_reaps_descendant_and_preserves_nonzero_exit(tmp_path: Path) -> None:
    import psutil
    from blc_portable.launcher.main import _run_setup

    marker = tmp_path / "started"
    code = (
        "import subprocess,sys,time,pathlib;"
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(20)']);"
        "pathlib.Path(sys.argv[1]).write_text(str(p.pid));time.sleep(20)"
    )
    with pytest.raises(_sp.TimeoutExpired):
        _run_setup([sys.executable, "-c", code, str(marker)], env=dict(os.environ), timeout=3)
    assert not psutil.pid_exists(int(marker.read_text()))
    failed = [sys.executable, "-c", "import sys;print('setup error',file=sys.stderr);sys.exit(5)"]
    with pytest.raises(_sp.CalledProcessError) as error:
        _run_setup(failed, env=dict(os.environ), timeout=5, check=True)
    assert error.value.returncode == 5 and "setup error" in error.value.stderr


def test_lock_files_exist_in_disk() -> None:
    """Both py311 and py312 lock files must exist on disk."""
    assert (_lock_dir / "requirements-runtime-py311-win-x64.lock").exists()
    assert (_lock_dir / "requirements-runtime-py312-win-x64.lock").exists()
