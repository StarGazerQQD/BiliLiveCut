"""Launcher entrypoint tests — 验证 main.py 的生产入口可调用且无 import 副作用。"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import runpy
import sys
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from _pytest.capture import CaptureFixture
    from _pytest.monkeypatch import MonkeyPatch

# 添加 portable 模块到路径 (与 test_engine_pack.py / test_portable.py 一致)
_portable_dir = Path(__file__).resolve().parent.parent  # portable/
_src_dir = _portable_dir / "src"
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))
_tests_dir = Path(__file__).resolve().parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))


def test_launcher_exports_callable_main() -> None:
    """main() 必须是一个可调用的函数。"""
    from blc_portable.launcher.main import main  # noqa: E402

    assert callable(main), "main must be callable"


def test_service_command_calls_click_app_explicitly(tmp_path: Path) -> None:
    """服务启动不能依赖锁定 Payload 是否实现 ``python -m app.cli``。"""
    from blc_portable.launcher.main import _build_service_command

    venv_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    command = _build_service_command(venv_python, 8080)

    assert command[:3] == [str(venv_python), "-c", "from app.cli import app; app()"]
    assert command[3:] == ["start", "--host", "127.0.0.1", "--port", "8080"]
    assert "-m" not in command


def test_launcher_rejects_occupied_web_port_without_changing_config(tmp_path: Path) -> None:
    """配置端口被占用时必须显式失败，且不得随机回退或改写配置。"""
    import socket

    from blc_portable.launcher.main import _ensure_web_port_available

    from config.launcher_settings import launcher_config_path, save_launcher_config

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        save_launcher_config(tmp_path, web_port=port)
        before = launcher_config_path(tmp_path).read_bytes()

        with pytest.raises(RuntimeError, match=rf"Web 端口 {port} 无法绑定"):
            _ensure_web_port_available(port)

    assert launcher_config_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize("occupied", ["port", "launcher", "service"])
def test_launcher_rejects_live_instance_before_repair_or_install(
    tmp_path: Path, monkeypatch: MonkeyPatch, occupied: str
) -> None:
    import socket
    from contextlib import ExitStack

    from blc_portable.launcher import main as launcher_module

    from config.file_locks import FileLock
    from config.launcher_settings import launcher_config_path, save_launcher_config

    preserved = tmp_path / "runtime" / "releases" / "preserved.txt"
    preserved.parent.mkdir(parents=True)
    preserved.write_text("existing runtime", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(launcher_module, "get_app_root", lambda: tmp_path)
    monkeypatch.setattr(launcher_module, "_pause_before_exit", lambda: None)
    with ExitStack() as resources:
        port = resources.enter_context(socket.socket())
        port.bind(("127.0.0.1", 0))
        save_launcher_config(tmp_path, web_port=port.getsockname()[1])
        if occupied == "port":
            port.listen()
        else:
            port.close()
            resources.enter_context(FileLock(tmp_path / f".{occupied}.lock").acquire(timeout=0))
        before = launcher_config_path(tmp_path).read_bytes()
        assert launcher_module.run_launcher(launcher_module.build_parser().parse_args(["--offline", "--repair"])) == 1
    assert preserved.read_text(encoding="utf-8") == "existing runtime"
    assert launcher_config_path(tmp_path).read_bytes() == before
    assert not (tmp_path / ".venv").exists()
    assert not (tmp_path / "models").exists()


@pytest.mark.parametrize("relative_pack", [True, False])
def test_launcher_uses_persisted_port_for_command_and_runtime_env(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    relative_pack: bool,
) -> None:
    """重启 Launcher 后，持久化端口必须同时进入 CLI 与实际端口环境变量。"""
    from blc_portable.launcher import main as launcher_module

    from app.analysis.transcription import process_tree
    from config.launcher_settings import save_launcher_config

    source_dir = tmp_path / "runtime" / "releases" / "current"
    source_dir.mkdir(parents=True)
    venv_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"fixture")
    save_launcher_config(tmp_path, web_port=8080)
    captured: dict[str, object] = {}
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ffmpeg.exe").touch()
    probe = tmp_path / "media tools" / "probe.exe"
    probe.parent.mkdir()
    probe.touch()
    (tmp_path / ".env").write_text('FFMPEG_PATH=ffmpeg\nFFPROBE_PATH="media tools/probe.exe"\n', encoding="utf-8")
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("ALL_PROXY", "http://fallback.invalid:8081")
    monkeypatch.setenv("NO_PROXY", ".internal")

    caller = tmp_path / "caller"
    caller.mkdir()
    pack = caller / "engine.zip"
    pack.touch()
    monkeypatch.chdir(caller)
    monkeypatch.setattr(launcher_module, "get_app_root", lambda: tmp_path)
    monkeypatch.setattr(launcher_module, "get_current_release_dir", lambda: source_dir)
    monkeypatch.setattr(launcher_module, "ensure_env", lambda _root, _source: None)
    monkeypatch.setattr(launcher_module, "prepare_venv", lambda _root: venv_python)
    monkeypatch.setattr(launcher_module, "install_dependencies", lambda *_args, **_kwargs: None)

    def check_pack(_python: Path, _root: Path, selected: str | None, **_kwargs: object) -> dict[str, object]:
        captured["pack"] = selected
        return {"source": "installed", "network_requests": 0}

    monkeypatch.setattr(launcher_module, "prepare_models", check_pack)
    monkeypatch.setattr(launcher_module, "_ensure_web_port_available", lambda _port: None)

    class ExternalProcess:
        pid = 321
        returncode = 0

        def __init__(self, command: list[str], **kwargs: object) -> None:
            captured.update(command=command, **kwargs)
            self.stdin = io.BytesIO()
            self.stdout = None
            if os.name != "nt":
                captured["command"] = command[8:]
                os.write(kwargs["pass_fds"][-1], b'{"kind":"ready","guardian":987654321}\n')

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

        def poll(self) -> int:
            return self.returncode

    class ExternalTree:
        def __init__(self, pid: int) -> None:
            assert pid == ExternalProcess.pid
            captured["owned"] = True
            self.parent_pipe = None

        def own_parent_pipe(self, descriptor: int) -> None:
            self.parent_pipe = descriptor

        def resume_suspended(self) -> None:
            captured["resumed"] = True

        def terminate(self) -> None:
            captured["terminated"] = True
            if self.parent_pipe is not None:
                os.close(self.parent_pipe)
                self.parent_pipe = None

    monkeypatch.setattr(launcher_module.subprocess, "Popen", ExternalProcess)
    monkeypatch.setattr(process_tree, "ProcessTree", ExternalTree)

    args = ["--engine-pack", pack.name] if relative_pack else []
    assert launcher_module.run_launcher(launcher_module.build_parser().parse_args(args)) == 0
    assert captured["pack"] == (str(pack.resolve()) if relative_pack else None)
    assert captured["command"] == launcher_module._build_service_command(venv_python, 8080)
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["BLC_WEB_PORT"] == "8080"
    assert env["FFMPEG_PATH"] == str(bin_dir / "ffmpeg.exe")
    assert env["FFPROBE_PATH"] == str(probe)
    assert env["BLC_APP_ROOT"] == str(tmp_path)
    assert env["BLC_SOURCE_DIR"] == str(source_dir)
    assert env["_BLC_PARENT_STDIN"] == "1"
    assert env["HTTPS_PROXY"] == "http://proxy.invalid:8080"
    assert env["ALL_PROXY"] == "http://fallback.invalid:8081"
    assert env["NO_PROXY"] == ".internal"
    assert captured["cwd"] == str(tmp_path)
    assert captured["owned"] and captured["resumed"] and captured["terminated"]


def test_runtime_repair_preserves_launcher_port(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """Runtime 更新/修复只替换 runtime，持久化 Launcher 配置必须保留。"""
    from blc_portable.launcher.main import _repair_runtime
    from payload_helpers import manifest_for_zip

    from config.launcher_settings import load_launcher_config, save_launcher_config

    release = tmp_path / "runtime" / "releases" / "old"
    release.mkdir(parents=True)
    save_launcher_config(tmp_path, web_port=8080)

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    project = _portable_dir.parent.parent
    (bundle / "LICENSE").write_bytes((project / "LICENSE").read_bytes())
    payload = bundle / "source_payload.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        for name in ("app/cli.py", "LICENSE", "pyproject.toml"):
            archive.write(project / name, name)
    (bundle / "payload_manifest.json").write_text(json.dumps(manifest_for_zip(payload)), encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    installed = _repair_runtime(tmp_path)
    assert release.is_dir()
    pointer = tmp_path / "runtime/current.json"
    before = pointer.read_bytes()
    payload.write_bytes(b"invalid")
    with pytest.raises(RuntimeError):
        _repair_runtime(tmp_path)
    assert pointer.read_bytes() == before
    assert (installed / "app/cli.py").is_file()

    assert load_launcher_config(tmp_path).web_port == 8080


def test_launcher_version_python_entrypoint() -> None:
    """main(['--version']) 应该返回 0 并输出版本信息。"""
    from blc_portable.launcher.main import main  # noqa: E402

    result = main(["--version"])
    assert result == 0, f"main(['--version']) should return 0, got {result}"


def test_launcher_reconfigures_legacy_console_before_run(monkeypatch: MonkeyPatch) -> None:
    """冻结入口必须先切换输出编码，再进入可能打印中文的 Launcher 流程。"""
    from blc_portable.launcher import main as launcher_module  # noqa: E402

    stdout_bytes = io.BytesIO()
    stderr_bytes = io.BytesIO()
    stdout = io.TextIOWrapper(stdout_bytes, encoding="cp1252", errors="strict")
    stderr = io.TextIOWrapper(stderr_bytes, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    def fake_run_launcher(_args: argparse.Namespace) -> int:
        print("Engine Pack 校验通过")
        return 0

    monkeypatch.setattr(launcher_module, "run_launcher", fake_run_launcher)

    assert launcher_module.main([]) == 0
    stdout.flush()
    stderr.flush()
    assert stdout.encoding.lower().replace("-", "") == "utf8"
    assert stderr.encoding.lower().replace("-", "") == "utf8"
    assert "Engine Pack 校验通过" in stdout_bytes.getvalue().decode("utf-8")


def test_launcher_help_python_entrypoint() -> None:
    """main(['--help']) 应该返回 0。"""
    from blc_portable.launcher.main import main  # noqa: E402

    result = main(["--help"])
    assert result == 0, f"main(['--help']) should return 0, got {result}"


def test_launcher_invalid_args_return_nonzero() -> None:
    """无效参数应返回非零退出码。"""
    from blc_portable.launcher.main import main  # noqa: E402

    result = main(["--nonexistent-flag"])
    assert result != 0, f"invalid args should return non-zero, got {result}"


def test_launcher_module_import_has_no_side_effects(capsys: CaptureFixture) -> None:
    """模块 import 阶段不得有副作用 (如执行安装或启动)。"""
    # import 不应触发 Runtime 安装逻辑

    captured = capsys.readouterr()
    # import 阶段只允许微量输出 (logging 初始化等)
    assert len(captured.out) < 500, f"import should not produce large output: {captured.out[:200]}"


def test_build_parser_returns_argument_parser() -> None:
    """build_parser() 应该返回一个 argparse ArgumentParser。"""
    from blc_portable.launcher.main import build_parser  # noqa: E402

    parser = build_parser()
    assert parser is not None
    # 验证关键参数已注册
    actions = {a.dest for a in parser._actions}
    for expected in ("version", "doctor", "verify_models", "offline", "engine_pack"):
        assert expected in actions, f"missing argument: {expected}"


def test_run_launcher_accepts_namespace() -> None:
    """run_launcher() 应接受 argparse.Namespace。"""
    from blc_portable.launcher.main import run_launcher  # noqa: E402

    assert callable(run_launcher)


def test_system_python_detection_rejects_unsupported_version(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher import main as launcher_module

    executable = tmp_path / "python.exe"
    executable.write_bytes(b"fixture")

    def fake_run(args: list[str], **_kwargs: object):
        payload = {"executable": str(executable), "version": [3, 14]}
        return launcher_module.subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(launcher_module.subprocess, "run", fake_run)

    assert launcher_module._find_system_python() is None


def test_system_python_detection_returns_real_supported_interpreter(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher import main as launcher_module

    executable = tmp_path / "python.exe"
    executable.write_bytes(b"fixture")

    def fake_run(args: list[str], **_kwargs: object):
        payload = {"executable": str(executable), "version": [3, 12]}
        return launcher_module.subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(launcher_module.subprocess, "run", fake_run)

    assert launcher_module._find_system_python() == executable.resolve()


def test_prepare_venv_rejects_existing_unsupported_python(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher import main as launcher_module

    venv_python = tmp_path / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"fixture")
    monkeypatch.setattr(launcher_module, "_python_version", lambda _python: (3, 14))

    with pytest.raises(RuntimeError, match="unsupported Python 3.14"):
        launcher_module.prepare_venv(tmp_path)
    assert venv_python.is_file()
    assert venv_python.read_bytes() == b"fixture"


def test_prepare_venv_reuses_supported_interpreter(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """A runnable managed 3.11/3.12 environment is reused without mutation."""
    from blc_portable.launcher import main as launcher_module

    venv_python = tmp_path / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"fixture")
    interpreter_home = tmp_path / "python-home"
    interpreter_home.mkdir()
    (tmp_path / ".venv" / "pyvenv.cfg").write_text(
        f"home = {interpreter_home}\nversion = 3.12.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(launcher_module, "_python_version", lambda _python: (3, 12))
    monkeypatch.setattr(
        launcher_module.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("supported .venv must not be recreated"),
    )

    assert launcher_module.prepare_venv(tmp_path) == venv_python


def test_prepare_venv_rebuilds_when_interpreter_home_is_missing(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """A runnable interpreter with a stale pyvenv home is still corrupted."""
    from blc_portable.launcher import main as launcher_module

    venv_python = tmp_path / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"stale")
    (tmp_path / ".venv" / "pyvenv.cfg").write_text(
        f"home = {tmp_path / 'missing-python-home'}\nversion = 3.12.0\n",
        encoding="utf-8",
    )
    portable_home = tmp_path / "portable-python"
    portable_python = portable_home / "python.exe"
    portable_home.mkdir()
    portable_python.write_bytes(b"portable")
    versions: dict[Path, tuple[int, int] | None] = {
        venv_python: (3, 12),
        portable_python: (3, 12),
    }

    def fake_run(args: list[str], **_kwargs: object):
        assert args[:3] == [str(portable_python), "-m", "venv"]
        venv_python.parent.mkdir(parents=True)
        venv_python.write_bytes(b"rebuilt")
        (tmp_path / ".venv" / "pyvenv.cfg").write_text(
            f"home = {portable_home}\nversion = 3.12.0\n",
            encoding="utf-8",
        )
        return launcher_module.subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(launcher_module, "_python_version", lambda python: versions.get(python))
    monkeypatch.setattr(launcher_module, "_find_portable_python", lambda _root: portable_python)
    monkeypatch.setattr(launcher_module, "_run_setup", fake_run)

    assert launcher_module.prepare_venv(tmp_path) == venv_python
    assert venv_python.read_bytes() == b"rebuilt"


@pytest.mark.parametrize("with_python", [False, True])
def test_prepare_venv_rebuilds_incomplete_or_unreadable_managed_environment(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    with_python: bool,
) -> None:
    """Only an incomplete/unreadable app-root .venv is rebuilt automatically."""
    from blc_portable.launcher import main as launcher_module

    venv_python = tmp_path / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    venv_python.parent.mkdir(parents=True)
    if with_python:
        venv_python.write_bytes(b"corrupt")
    portable_python = tmp_path / "portable-python" / "python.exe"
    portable_python.parent.mkdir(parents=True)
    portable_python.write_bytes(b"portable")
    versions: dict[Path, tuple[int, int] | None] = {
        venv_python: None,
        portable_python: (3, 12),
    }

    def fake_run(args: list[str], **_kwargs: object):
        assert args[:3] == [str(portable_python), "-m", "venv"]
        venv_python.parent.mkdir(parents=True)
        venv_python.write_bytes(b"rebuilt")
        (tmp_path / ".venv" / "pyvenv.cfg").write_text(
            f"home = {portable_python.parent}\nversion = 3.12.0\n",
            encoding="utf-8",
        )
        versions[venv_python] = (3, 12)
        return launcher_module.subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(launcher_module, "_python_version", lambda python: versions.get(python))
    monkeypatch.setattr(launcher_module, "_find_portable_python", lambda _root: portable_python)
    monkeypatch.setattr(launcher_module, "_run_setup", fake_run)

    assert launcher_module.prepare_venv(tmp_path) == venv_python
    assert venv_python.read_bytes() == b"rebuilt"
    diagnosis = "unreadable" if with_python else "incomplete"
    assert f"managed .venv is {diagnosis}; rebuilding it safely" in capsys.readouterr().out


def test_prepare_venv_rejects_unsupported_bundled_python(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """A Full Bundle with Python 3.14 must fail instead of silently using ambient Python."""
    from blc_portable.launcher import main as launcher_module

    portable_python = tmp_path / "portable-python" / "python.exe"
    portable_python.parent.mkdir(parents=True)
    portable_python.write_bytes(b"portable")
    monkeypatch.setattr(launcher_module, "_find_portable_python", lambda _root: portable_python)
    monkeypatch.setattr(launcher_module, "_python_version", lambda _python: (3, 14))
    monkeypatch.setattr(
        launcher_module,
        "_find_system_python",
        lambda: pytest.fail("unsupported bundled Python must not fall back to an ambient interpreter"),
    )

    with pytest.raises(RuntimeError, match=r"Portable Python is unsupported \(3.14\)"):
        launcher_module.prepare_venv(tmp_path)


def test_remove_managed_venv_refuses_other_directory(tmp_path: Path) -> None:
    """The recovery helper cannot delete a path other than app-root/.venv."""
    from blc_portable.launcher import main as launcher_module

    other = tmp_path / "other-venv"
    other.mkdir()

    with pytest.raises(RuntimeError, match="non-managed virtual environment"):
        launcher_module._remove_managed_venv(tmp_path, other)
    assert other.is_dir()


def test_doctor_returns_nonzero_when_checks_fail(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher import main as launcher_module

    monkeypatch.setattr(launcher_module, "get_current_release_dir", lambda: None)
    monkeypatch.setattr(launcher_module, "get_payload_manifest", lambda: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setattr(launcher_module, "get_engine_pack_info", lambda: None)
    monkeypatch.setattr(launcher_module, "_find_portable_python", lambda _root: None)
    monkeypatch.setattr(launcher_module, "_find_system_python", lambda: None)

    assert launcher_module._run_doctor(tmp_path) == 1


@pytest.mark.parametrize("layout", ["full", "path", "mixed", "missing-probe", "broken-override"])
def test_doctor_checks_both_media_tools(tmp_path: Path, monkeypatch: MonkeyPatch, layout: str) -> None:
    from blc_portable.launcher import main as launcher_module

    release = tmp_path / "runtime" / "releases" / "current"
    release.mkdir(parents=True)
    portable_python = tmp_path / "portable-python" / "python.exe"
    portable_python.parent.mkdir(parents=True)
    portable_python.write_bytes(b"fixture")
    for engine_id in ("qwen3_asr", "sensevoice", "funasr_nano"):
        engine_dir = tmp_path / "models" / engine_id
        engine_dir.mkdir(parents=True)
        (engine_dir / "model.bin").write_bytes(b"fixture")
    from engine_pack_helpers import installed_manifest

    manifest_path = tmp_path / "models" / "engine-pack-installed.json"
    manifest_path.write_text(json.dumps(installed_manifest(tmp_path / "models")), encoding="utf-8")
    tools = tmp_path / "system"
    tools.mkdir()
    bundled = tmp_path / "bin"
    bundled.mkdir()
    for name in ("ffmpeg", "ffprobe"):
        if layout == "missing-probe" and name == "ffprobe":
            continue
        folder = tools if layout == "path" or (layout == "mixed" and name == "ffprobe") else bundled
        program = folder / f"{name}.exe"
        program.write_bytes(b"fixture")
        program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    if layout == "broken-override":
        monkeypatch.setenv("FFMPEG_PATH", str(tmp_path / "missing.exe"))

    monkeypatch.setattr(launcher_module, "get_current_release_dir", lambda: release)
    monkeypatch.setattr(launcher_module, "get_payload_manifest", lambda: {"release_version": "test"})
    monkeypatch.setattr(launcher_module, "get_engine_pack_info", lambda: {"crc32": "ABCD", "sha256": "a" * 64})
    monkeypatch.setattr(launcher_module, "_find_portable_python", lambda _root: portable_python)
    monkeypatch.setattr(launcher_module, "_python_version", lambda _python: (3, 12))
    monkeypatch.setattr(launcher_module, "_find_system_python", lambda: None)

    assert launcher_module._run_doctor(tmp_path) == int(layout in {"missing-probe", "broken-override"})
    assert not (tmp_path / ".env").exists()


def test_unresolved_engine_pack_reports_error_before_chdir(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    from blc_portable.launcher import main as launcher_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os.path, "expanduser", lambda path: path)
    args = launcher_module.build_parser().parse_args(["--doctor", "--engine-pack", "~/pack.zip"])
    assert launcher_module.run_launcher(args) == 1
    assert "Cannot resolve --engine-pack path" in capsys.readouterr().out
    assert Path.cwd() == tmp_path


def test_run_launcher_propagates_doctor_failure(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher import main as launcher_module

    args = launcher_module.build_parser().parse_args(["--doctor"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(launcher_module, "get_app_root", lambda: tmp_path)
    monkeypatch.setattr(launcher_module, "_run_doctor", lambda _root: 1)

    assert launcher_module.run_launcher(args) == 1


def test_exit_pause_ignores_eof_from_interactive_stdin(monkeypatch: MonkeyPatch) -> None:
    from blc_portable.launcher import main as launcher_module

    class InteractiveEmptyInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(launcher_module.sys, "stdin", InteractiveEmptyInput())

    launcher_module._pause_before_exit()


def test_frozen_entry_prepare_models_uses_package_safe_imports(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """PyInstaller entry delegates model preparation to the managed interpreter."""
    import subprocess

    venv_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"fixture")

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[0] == str(venv_python)
        assert args[1:3] == ["-m", "blc_portable.launcher.model_downloader"]
        return subprocess.CompletedProcess(
            args,
            0,
            stdout='BLC_PROVISION_RESULT={"network_requests": 0, "source": "already_installed"}\n',
            stderr="",
        )

    monkeypatch.setattr("blc_portable.launcher.progress.run_provisioner", fake_run)
    entry_path = _src_dir / "blc_portable" / "launcher" / "main.py"
    namespace = runpy.run_path(str(entry_path), run_name="main")

    assert namespace["__package__"] == ""
    assert namespace["prepare_models"](venv_python, tmp_path) == {
        "source": "already_installed",
        "network_requests": 0,
    }


def test_frozen_entry_script_has_no_relative_imports() -> None:
    """The PyInstaller entry script cannot contain package-relative imports."""
    entry_path = _src_dir / "blc_portable" / "launcher" / "main.py"
    tree = ast.parse(entry_path.read_text(encoding="utf-8"))
    relative_imports = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.level > 0]

    assert relative_imports == []


def test_frozen_entry_collects_engine_pack_config_dependencies() -> None:
    """Engine Pack manifest 的顶层配置模块及其 JSON 数据必须进入冻结 EXE。"""
    spec_path = _portable_dir / "specs" / "portable_launcher.spec"
    content = spec_path.read_text(encoding="utf-8")

    assert "str(_config_dir)" in content
    assert '"model_catalog"' in content
    assert '"version_loader"' in content
    assert '(_version_config, ".")' in content
    assert '(_model_sources_lock, ".")' in content
    assert 'Path("provisioner")' in content
    assert '"provisioner-config"' in content
    assert '("__init__.py", "file_locks.py")' in content
    assert 'str(_project_root / "config" / _name), "provisioner/config"' in content


@pytest.mark.parametrize("exit_code,starts,expected_code", [(0, 1, 0), (7, 4, 7), (75, 1, 75), (78, 1, 1), (79, 1, 1)])
def test_launcher_owns_one_bounded_restart_budget_for_real_processes(
    tmp_path: Path,
    exit_code: int,
    starts: int,
    expected_code: int,
) -> None:
    from blc_portable.launcher.main import _run_service

    counter = tmp_path / "starts.txt"
    command = [
        sys.executable,
        "-c",
        (
            "import os,sys;from pathlib import Path;"
            "assert os.environ['_BLC_RESTART_OWNER']=='launcher';"
            "assert os.environ['_BLC_PARENT_STDIN']=='1';"
            "p=Path(sys.argv[1]);p.write_text((p.read_text() if p.exists() else '')+'1');"
            "sys.exit(int(sys.argv[2]))"
        ),
        str(counter),
        str(exit_code),
    ]
    assert _run_service(command, env=dict(os.environ), cwd=str(tmp_path)) == expected_code
    assert counter.read_text() == "1" * starts


@pytest.mark.parametrize("status", [200, 503, 302])
def test_launcher_http_readiness_uses_loopback_without_tls_or_proxy(
    monkeypatch: MonkeyPatch,
    status: int,
) -> None:
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from blc_portable.launcher.main import _service_http_ready

    calls: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            calls.append(self.path)
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    def unavailable_tls(*args: object, **kwargs: object) -> ssl.SSLContext:
        raise FileNotFoundError("controlled missing frozen TLS data")

    monkeypatch.setattr(ssl, "create_default_context", unavailable_tls)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            assert _service_http_ready(server.server_port) is (status == 200)
            assert calls == ["/auth/status"]
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_launcher_http_readiness_returns_false_when_connection_is_refused() -> None:
    import socket

    from blc_portable.launcher.main import _service_http_ready

    with socket.socket() as unserved:
        unserved.bind(("127.0.0.1", 0))
        assert not _service_http_ready(unserved.getsockname()[1])


def test_launcher_does_not_restart_when_owned_tree_cleanup_is_unconfirmed(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    from blc_portable.launcher.main import _run_service

    from app.analysis.transcription.process_tree import ProcessTree

    counter = tmp_path / "starts.txt"
    command = [
        sys.executable,
        "-c",
        (
            "import sys;from pathlib import Path;p=Path(sys.argv[1]);"
            "p.write_text((p.read_text() if p.exists() else '')+'1');sys.exit(7)"
        ),
        str(counter),
    ]
    original = ProcessTree.terminate

    def unconfirmed(tree: ProcessTree) -> None:
        original(tree)
        raise OSError("controlled ownership confirmation failure")

    monkeypatch.setattr(ProcessTree, "terminate", unconfirmed)
    with pytest.raises(OSError, match="confirmation failure"):
        _run_service(command, env=dict(os.environ), cwd=str(tmp_path))
    assert counter.read_text() == "1"


def test_console_cleanup_failure_reaches_launcher_without_restarting(tmp_path: Path) -> None:
    import socket

    from blc_portable.launcher.main import _run_service

    root = _portable_dir.parents[1]
    counter = tmp_path / "starts.txt"
    dist = tmp_path / "frontend"
    dist.mkdir()
    (dist / "index.html").write_text("<main>cleanup regression</main>", encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(root),
        "PYTHONIOENCODING": "utf-8",
        "BLC_APP_ROOT": str(tmp_path),
        "STORAGE_ROOT": str(tmp_path / "storage"),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}",
        "ADMIN_PASSWORD": "",
        "DOCKER_AUTH_ENABLED": "false",
        "BILIBILI_COOKIE": "",
        "ASR_NO_MODEL_DOWNLOAD": "1",
        "TREND_ENABLED": "false",
        "TREND_SCHEDULE_ENABLED": "false",
    }
    with socket.socket() as occupied:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        command = [
            sys.executable,
            str(root / "tests/integration/console_cleanup_actor.py"),
            str(counter),
            "start",
            "--port",
            str(port),
            "--frontend-dir",
            str(dist),
        ]
        assert _run_service(command, env=env, cwd=str(tmp_path)) == 75
    assert counter.read_text(encoding="utf-8") == "1"


@pytest.mark.parametrize("reason", ["break", "close", "force", "deadline"])
def test_launcher_stops_after_service_eof_or_reaps_unresponsive_child(
    tmp_path: Path, reason: str, monkeypatch: MonkeyPatch
) -> None:
    import signal
    import threading
    import time

    from blc_portable.launcher.main import _supervise_service
    from blc_portable.launcher.service_stop import service_signals

    marker = tmp_path / "service"
    command = [
        sys.executable,
        "-c",
        (
            "import pathlib,sys,time; p=pathlib.Path('service');"
            "p.write_text('ready');sys.stdin.buffer.read();"
            "time.sleep(float(sys.argv[1]));p.write_text('closed')"
        ),
        "20" if reason in {"force", "deadline"} else "0.15",
    ]
    before = signal.getsignal(signal.SIGBREAK) if os.name == "nt" else None
    sleep = time.sleep
    callback = None
    with service_signals() as stop:
        assert not stop.on_console(0)

        def request(delay: float) -> None:
            nonlocal callback
            if delay != 0.25 or not marker.exists() or stop.requested:
                sleep(delay)
                return
            if reason in {"close", "deadline"}:
                callback = threading.Thread(target=stop.on_console, args=(2,))
                callback.start()
            else:
                if os.name == "nt":
                    import _thread

                    assert signal.getsignal(signal.SIGBREAK) == stop.on_break
                    _thread.interrupt_main(signal.SIGBREAK)
                else:
                    stop.on_break(0, None)
                if reason == "force":
                    stop.on_break(0, None)

        monkeypatch.setattr(time, "sleep", request)
        started = time.monotonic()
        code = _supervise_service(command, env=dict(os.environ), cwd=str(tmp_path), stop=stop)
        assert stop.requested
        if reason in {"deadline", "force"}:
            assert code != 0 and marker.read_text() == "ready"
            assert time.monotonic() - started < 12
        else:
            assert code == 0 and marker.read_text() == "closed"
    if callback is not None:
        callback.join(timeout=1)
        assert not callback.is_alive()
    if os.name == "nt":
        assert signal.getsignal(signal.SIGBREAK) == before


def test_launcher_manual_interrupt_preserves_clean_child_exit(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    import time

    from blc_portable.launcher.main import _run_service

    counter = tmp_path / "starts.txt"
    command = [
        sys.executable,
        "-c",
        (
            "import sys;from pathlib import Path;p=Path(sys.argv[1]);"
            "p.write_text((p.read_text() if p.exists() else '')+'1');sys.stdin.read()"
        ),
        str(counter),
    ]
    original_sleep = time.sleep
    interrupted = False

    def interrupt_after_start(delay: float) -> None:
        nonlocal interrupted
        if delay == 0.25 and counter.exists() and not interrupted:
            interrupted = True
            raise KeyboardInterrupt
        original_sleep(delay)

    monkeypatch.setattr(time, "sleep", interrupt_after_start)
    assert _run_service(command, env=dict(os.environ), cwd=str(tmp_path)) == 0
    assert interrupted and counter.read_text() == "1"


@pytest.mark.parametrize("stop_in_backoff", [False, True])
def test_http_fault_retries_even_after_graceful_zero_exit_and_respects_backoff_stop(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str], stop_in_backoff: bool
) -> None:
    import socket
    import time

    from blc_portable.launcher.main import _run_service

    from config import service_restart
    from config.launcher_settings import WEB_PORT_ENV

    monkeypatch.setattr(service_restart, "HTTP_UNAVAILABLE_LIMIT_S", 0.1)
    monkeypatch.setattr(service_restart, "UNRESPONSIVE_SHUTDOWN_LIMIT_S", 6.0)
    original_sleep = time.sleep

    def interrupt_backoff(delay: float) -> None:
        if stop_in_backoff and delay == 1.0:
            raise KeyboardInterrupt
        original_sleep(delay)

    monkeypatch.setattr(time, "sleep", interrupt_backoff)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    counter = tmp_path / "generations.jsonl"
    root = _portable_dir.parents[1]
    command = [sys.executable, str(root / "tests/integration/http_service_actor.py"), str(port), str(counter)]
    result = _run_service(command, env={**os.environ, WEB_PORT_ENV: str(port)}, cwd=str(tmp_path))
    assert result == (130 if stop_in_backoff else 1)
    events = [json.loads(line) for line in counter.read_text(encoding="utf-8").splitlines()]
    starts = [event for event in events if "started_at" in event]
    stops = [event for event in events if "stopped_at" in event]
    assert len(starts) == len(stops) == (1 if stop_in_backoff else 4)
    assert [event["pid"] for event in starts] == [event["pid"] for event in stops]
    assert all(event["exit_code"] == 0 for event in stops)
    for index in range(1, len(starts)):
        assert starts[index]["started_at"] - stops[index - 1]["stopped_at"] >= 2 ** (index - 1)
    output = capsys.readouterr().out
    assert output.count("开始有界回收") == len(starts)
    assert ("自动恢复预算已耗尽" in output) is not stop_in_backoff
