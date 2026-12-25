"""BiliLiveCut Portable Launcher — 从 EXE 内置 Payload 释放源码并启动。

Startup flow:
1. Check persistent Runtime → if installed and intact, launch directly
2. Read EXE built-in Payload (source_payload.zip + payload_manifest.json)
3. Verify Payload SHA-256
4. Atomic install to runtime/releases/<release-id>/
5. Python/deps/FFmpeg detection
6. 模型准备: installed -> Engine Pack -> online download
7. Launch app.cli serve
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from dotenv import dotenv_values

from blc_portable.console import configure_console_encoding
from blc_portable.diagnostics import exception_summary, redact_diagnostic
from blc_portable.launcher.service_stop import ServiceStop, service_signals
from blc_portable.payload.manifest import RELEASE_VERSION as RELEASE_VERSION
from blc_portable.payload.manifest import SOURCE_COMMIT_SHORT
from blc_portable.payload.manifest import VERSION_LABEL as VERSION
from config import file_locks as shared_file_locks
from config.file_locks import FileLock
from config.launcher_settings import APP_ROOT_ENV, WEB_PORT_ENV, load_launcher_config, validate_web_port

if TYPE_CHECKING:
    import psutil

# -- Constants ──────────────────────────────────────────────────
APP_NAME = "BiliLiveCut"
# NOTE: RELEASE_ID 将在获得 Payload SHA-256 后动态生成 (内容寻址)
SUPPORTED_PYTHON_VERSIONS = frozenset({(3, 11), (3, 12)})

VENV_DIR = ".venv"
WHEELS_DIR = os.path.join("vendor", "wheels")

# China mirror
PIP_INDEX = "https://mirrors.aliyun.com/pypi/simple/"
PIP_EXTRA_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
PIP_TRUSTED_HOSTS = ["mirrors.aliyun.com", "pypi.tuna.tsinghua.edu.cn"]


# -- Resource paths ──────────────────────────────────────────────


def get_bundled_resource_path(rel: str) -> Path | None:
    """Get bundled resource path, compatible with PyInstaller and normal run。

    :param rel: relative path。
    :returns: 资源路径，not found返回 None。
    """
    if getattr(sys, "frozen", False):
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    else:
        base = Path(__file__).resolve().parent.parent.parent.parent / "dist" / "payload"

    p = base / rel
    return p if p.exists() else None


def get_payload_zip() -> Path:
    """Get embedded Payload ZIP path。

    :returns: Payload ZIP 路径。
    :raises RuntimeError: 找不到时。
    """
    p = get_bundled_resource_path("source_payload.zip")
    if p is None:
        raise RuntimeError("Built-in Payload not found (source_payload.zip). Ensure EXE embeds Payload correctly.")
    return p


def get_payload_manifest() -> dict[str, Any]:
    """Read and validate the current embedded Payload Manifest。

    :returns: Manifest dict。
    :raises RuntimeError: 找不到时。
    """
    p = get_bundled_resource_path("payload_manifest.json")
    if p is None:
        raise RuntimeError("Built-in Manifest not found (payload_manifest.json).")
    try:
        manifest = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise RuntimeError(f"Built-in Manifest is unreadable: {exc}") from exc
    from blc_portable.payload.manifest import MANIFEST_FORMAT_VERSION, validate_manifest_schema

    errors = validate_manifest_schema(manifest)
    if errors or manifest["format_version"] != MANIFEST_FORMAT_VERSION:
        raise RuntimeError("Built-in Manifest does not match the current Payload schema")
    return manifest


def get_engine_pack_info() -> dict[str, Any] | None:
    """Read and validate current embedded Engine Pack metadata。

    :returns: Engine Pack info dict, None if not embedded。
    """
    p = get_bundled_resource_path("engine_pack_info.json")
    if p is None:
        return None
    try:
        from blc_portable.engine_pack.schema import ExternalMetadata

        metadata = ExternalMetadata.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        raise RuntimeError(f"Embedded Engine Pack metadata is invalid: {exc}") from exc
    errors = metadata.validate()
    if errors:
        raise RuntimeError("Embedded Engine Pack metadata validation failed: " + "; ".join(errors))
    return metadata.to_dict()


# -- Runtime management ──────────────────────────────────────────


def get_app_root() -> Path:
    """Get Portable app root dir。委托给 runtime 模块。"""
    from blc_portable.runtime import get_app_root as _get

    return _get()


def get_releases_dir() -> Path:
    """Get releases dir。委托给 runtime 模块。"""
    from blc_portable.runtime import get_releases_dir as _get

    return _get()


def get_current_release_dir() -> Path | None:
    """Get currently active Release dir。委托给 runtime 模块。"""
    from blc_portable.runtime import get_current_release_dir as _get

    return _get()


def install_source_from_payload(app_root: Path) -> Path:
    """Atomic install from embedded Payload to Runtime。

    :param app_root: app root dir。
    :returns: installed Release dir。
    """
    import hashlib

    manifest = get_payload_manifest()
    zip_path = get_payload_zip()

    hasher = hashlib.sha256()
    with open(zip_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    expected_hash = hasher.hexdigest()

    from blc_portable.runtime.installer import install_from_payload as _installer

    return _installer(
        app_root,
        zip_path,
        manifest,
        expected_hash=expected_hash,
        expected_version=RELEASE_VERSION,
        expected_commit=SOURCE_COMMIT_SHORT,
    )


def ensure_data_dirs(app_root: Path) -> None:
    """ensure persistent data dirs存在。

    :param app_root: app root dir。
    """
    for d in ["config", "data", "storage", "models", "vendor", "bin", "logs"]:
        (app_root / d).mkdir(parents=True, exist_ok=True)


def ensure_env(app_root: Path, source_dir: Path) -> None:
    """如果 .env not found，从模板创建。

    :param app_root: app root dir。
    :param source_dir: source dir。
    """
    env_path = app_root / ".env"
    if env_path.exists():
        return

    template = source_dir / ".env.example"
    if not template.is_file():
        raise FileNotFoundError(f"Portable source is missing required environment template: {template}")

    template_lines = template.read_text(encoding="utf-8").splitlines()
    launcher_only_prefixes = ("PIP_INDEX_URL=", "PIP_EXTRA_INDEX_URL=")
    app_lines = [line for line in template_lines if not line.startswith(launcher_only_prefixes)]
    env_path.write_text("\n".join(app_lines) + "\n", encoding="utf-8")
    print("  .env created from template")


# -- Environment prep ──────────────────────────────────────────────


def _python_environment() -> dict[str, str]:
    """隔离受管 Python 的导入根，保留用户明确配置的网络和业务环境。"""
    env = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"):
        env.pop(name, None)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _inspect_python(command: Sequence[str]) -> tuple[Path, tuple[int, int]] | None:
    """Return the real interpreter path and version for one command."""
    probe = "import json,sys; print(json.dumps({'executable': sys.executable, 'version': list(sys.version_info[:2])}))"
    try:
        result = subprocess.run(
            [*command, "-c", probe],
            capture_output=True,
            text=True,
            timeout=10,
            env=_python_environment(),
        )
        if result.returncode != 0:
            return None
        payload = json.loads(result.stdout.strip())
        executable = Path(str(payload["executable"]))
        version_raw = payload["version"]
        if (
            not executable.is_file()
            or not isinstance(version_raw, list)
            or len(version_raw) != 2
            or not all(isinstance(part, int) for part in version_raw)
        ):
            return None
        return executable.resolve(), (version_raw[0], version_raw[1])
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def _python_version(python: Path) -> tuple[int, int] | None:
    """Return a Python executable's major/minor version when it is runnable."""
    inspected = _inspect_python((str(python),))
    return inspected[1] if inspected else None


def _find_system_python() -> Path | None:
    """Find a system Python interpreter supported by Portable locks."""
    candidates: list[tuple[str, ...]]
    if sys.platform == "win32":
        candidates = [("py", "-3.12"), ("py", "-3.11"), ("python",), ("python3",)]
    else:
        candidates = [("python3",), ("python",)]
    for command in candidates:
        try:
            inspected = _inspect_python(command)
            if inspected and inspected[1] in SUPPORTED_PYTHON_VERSIONS and ".venv" not in str(inspected[0]):
                return inspected[0]
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _find_portable_python(app_root: Path) -> Path | None:
    """Find Python in portable-python dir。

    :param app_root: app root dir。
    :returns: Python 路径。
    """
    pp = app_root / "portable-python"
    if not pp.exists():
        return None
    if sys.platform == "win32":
        candidates = [pp / "python.exe", pp / "python3.exe"]
    else:
        candidates = [pp / "bin" / "python3", pp / "bin" / "python"]
    for c in candidates:
        if c.exists():
            return c
    return None


def _managed_venv_metadata_valid(
    venv_dir: Path,
    expected_version: tuple[int, int] | None = None,
) -> bool:
    """Return whether a managed venv has complete, usable metadata.

    :param venv_dir: Managed virtual-environment directory.
    :param expected_version: Optional runnable interpreter version to match.
    :returns: Whether ``pyvenv.cfg`` identifies an existing interpreter home
        and a syntactically valid, matching Python version.
    """
    config_path = venv_dir / "pyvenv.cfg"
    try:
        fields = {
            key.strip().lower(): value.strip()
            for line in config_path.read_text(encoding="utf-8").splitlines()
            if "=" in line
            for key, value in (line.split("=", 1),)
        }
    except OSError:
        return False
    home_text = fields.get("home", "")
    version_text = fields.get("version", "")
    try:
        parsed_version = tuple(int(part) for part in version_text.split(".")[:2])
    except ValueError:
        return False
    if len(parsed_version) != 2 or not Path(home_text).is_dir():
        return False
    return expected_version is None or parsed_version == expected_version


_SETUP_PROGRESS_SECONDS = 10.0


def _run_setup(
    command: list[str], *, env: dict[str, str], timeout: float, check: bool = False, stage: str = ""
) -> subprocess.CompletedProcess[str]:
    """在受管进程树中执行环境安装，保留超时与安装错误。"""
    from app.core.process_spawn import spawn_owned

    child, tree = spawn_owned(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    with child:
        try:
            started = time.monotonic()
            remaining = timeout
            while True:
                try:
                    interval = min(remaining, _SETUP_PROGRESS_SECONDS) if stage else remaining
                    stdout, stderr = child.communicate(timeout=interval)
                    break
                except subprocess.TimeoutExpired as exc:
                    elapsed = time.monotonic() - started
                    remaining = timeout - elapsed
                    if remaining <= 0 or not stage:
                        exc.timeout = timeout
                        raise
                    # 不转发 pip 输出，避免暴露索引凭据或将耗时误报为完成比例。
                    print(f"  {stage}，已用 {elapsed:.0f} 秒，超时上限 {timeout:g} 秒", flush=True)
        finally:
            tree.terminate()
            child.wait(timeout=5)
    result = subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


def prepare_venv(app_root: Path) -> Path:
    """Prepare the application-managed virtual environment.

    A runnable 3.11/3.12 environment is reused.  A runnable environment with
    another ABI is rejected explicitly because replacing it could hide an
    unsupported user/runtime selection.  An incomplete or unreadable
    ``<app_root>/.venv`` is safe to rebuild because that exact directory is
    owned by the Portable launcher.

    :param app_root: app root dir。
    :returns: venv python path。
    """
    venv_dir = app_root / VENV_DIR
    if sys.platform == "win32":
        venv_python = venv_dir / "Scripts" / "python.exe"
    else:
        venv_python = venv_dir / "bin" / "python"

    if venv_python.exists():
        existing_version = _python_version(venv_python)
        if existing_version in SUPPORTED_PYTHON_VERSIONS:
            if _managed_venv_metadata_valid(venv_dir, existing_version):
                return venv_python
            print("  managed .venv metadata is incomplete; rebuilding it safely...")
            _remove_managed_venv(app_root, venv_dir)
        elif existing_version is not None:
            version_text = ".".join(str(part) for part in existing_version)
            raise RuntimeError(
                f"Existing virtual environment uses unsupported Python {version_text}. "
                "Only Python 3.11 and 3.12 are supported."
            )
        else:
            print("  managed .venv is unreadable; rebuilding it safely...")
            _remove_managed_venv(app_root, venv_dir)
    elif venv_dir.exists():
        print("  managed .venv is incomplete; rebuilding it safely...")
        _remove_managed_venv(app_root, venv_dir)

    portable_py = _find_portable_python(app_root)
    if portable_py is not None:
        portable_version = _python_version(portable_py)
        if portable_version not in SUPPORTED_PYTHON_VERSIONS:
            version_text = ".".join(str(part) for part in portable_version) if portable_version else "unreadable"
            raise RuntimeError(
                f"Bundled Portable Python is unsupported ({version_text}). Only Python 3.11 and 3.12 are supported."
            )
        system_py = portable_py
    else:
        system_py = _find_system_python()
    if system_py is None:
        raise RuntimeError(
            "Compatible Python 3.11/3.12 not found. Install Python or place Portable Python in portable-python/.\n"
            "Portable Python download: https://www.python.org/downloads/windows/"
        )

    version = _python_version(system_py)
    if version not in SUPPORTED_PYTHON_VERSIONS:
        raise RuntimeError("Selected Python changed during detection. Only Python 3.11 and 3.12 are supported.")
    py_ver = ".".join(str(part) for part in version)

    print(f"  Python: {system_py} ({py_ver})")
    print("  creating venv...")
    command = [str(system_py), "-m", "venv", str(venv_dir)]
    try:
        result = _run_setup(command, timeout=120, env=_python_environment(), stage="正在创建虚拟环境")
    except (OSError, subprocess.SubprocessError) as exc:
        if venv_dir.exists():
            _remove_managed_venv(app_root, venv_dir)
        raise RuntimeError(
            _format_process_failure(
                "Virtual environment creation failed",
                system_py,
                returncode=None,
                stdout="",
                stderr="",
                root_exception=exception_summary(exc),
            )
        ) from exc
    if result.returncode != 0:
        if venv_dir.exists():
            _remove_managed_venv(app_root, venv_dir)
        raise RuntimeError(
            _format_process_failure(
                "Virtual environment creation failed",
                system_py,
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
                root_exception=f"process exited with code {result.returncode}",
            )
        )
    created_version = _python_version(venv_python)
    if created_version not in SUPPORTED_PYTHON_VERSIONS or not _managed_venv_metadata_valid(
        venv_dir,
        created_version,
    ):
        if venv_dir.exists():
            _remove_managed_venv(app_root, venv_dir)
        raise RuntimeError(
            "Virtual environment creation completed without a runnable Python 3.11/3.12 "
            "interpreter and complete pyvenv.cfg metadata."
        )
    return venv_python


def _remove_managed_venv(app_root: Path, candidate: Path) -> None:
    """Remove only the exact ``<app_root>/.venv`` directory.

    :param app_root: Portable application root.
    :param candidate: Directory proposed for removal.
    :raises RuntimeError: If the candidate is outside the managed location.
    """
    expected = (app_root.resolve() / VENV_DIR).resolve()
    actual = candidate.resolve()
    if actual != expected:
        raise RuntimeError(f"Refusing to remove non-managed virtual environment: {candidate}")
    if candidate.exists():
        shutil.rmtree(candidate)


def _format_process_failure(
    title: str,
    interpreter: Path,
    *,
    returncode: int | None,
    stdout: str | None,
    stderr: str | None,
    root_exception: str,
) -> str:
    """Build one actionable root-cause report for a child Python failure."""
    from blc_portable.diagnostics import redact_diagnostic

    return "\n".join(
        (
            title,
            f"Interpreter: {interpreter}",
            f"Return code: {returncode if returncode is not None else 'not started'}",
            f"stdout:\n{redact_diagnostic(stdout or '').strip() or '<empty>'}",
            f"stderr:\n{redact_diagnostic(stderr or '').strip() or '<empty>'}",
            f"Root exception: {redact_diagnostic(root_exception)}",
        )
    )


def _find_lock_file(venv_python: Path) -> Path:
    """Find the ABI-specific lock file, compatible with frozen and source modes.

    :param venv_python: venv python path, used to detect ABI.
    :returns: Path to the lock file.
    :raises RuntimeError: When no matching lock file exists.
    """
    r = subprocess.run(
        [str(venv_python), "-c", "import sys; v=sys.version_info[:2]; print(f'py{v[0]}{v[1]}')"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
        env=_python_environment(),
    )
    abi = r.stdout.strip()
    lock_name = f"requirements-runtime-{abi}-win-x64.lock"

    if getattr(sys, "frozen", False):
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
        candidate = base / "locks" / lock_name
        if candidate.exists():
            return candidate

    # Source/test mode
    candidate = Path(__file__).resolve().parent.parent.parent.parent / "locks" / lock_name
    if candidate.exists():
        return candidate

    raise RuntimeError(f"Lock file not found: {lock_name}\nOnly Python 3.11 and 3.12 are supported.")


def _find_local_wheelhouse(app_root: Path) -> Path | None:
    """Find a non-empty Full Bundle wheelhouse under the application root.

    :param app_root: Portable application root directory.
    :returns: The local wheelhouse path, or ``None`` when it is unavailable.
    """
    wheelhouse = app_root / WHEELS_DIR
    if wheelhouse.is_dir() and any(wheelhouse.glob("*.whl")):
        return wheelhouse
    return None


def _find_bootstrap_wheelhouse() -> Path | None:
    """Find the verified source-only wheels shared by Lite and Full."""
    if getattr(sys, "frozen", False):
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    else:
        base = Path(__file__).resolve().parent.parent.parent.parent / "dist"
    wheelhouse = base / "bootstrap-wheels"
    if wheelhouse.is_dir() and any(wheelhouse.glob("*.whl")):
        return wheelhouse
    return None


def _run_dependency_preflight(venv_python: Path) -> None:
    """Validate the supported ABI and all provisioning/runtime imports once.

    The check deliberately runs as one child process so a first-launch failure
    has one root report instead of a cascade of per-module warnings.

    :param venv_python: Python executable from the managed virtual environment.
    :raises RuntimeError: If Python or any required module is unavailable.
    """
    script = (
        "import sys; "
        "supported={(3,11),(3,12)}; version=sys.version_info[:2]; "
        "assert version in supported, f'unsupported Python {version[0]}.{version[1]}'; "
        "import fastapi; import uvicorn; import sqlmodel; import pydantic; "
        "import playwright; import openai; import huggingface_hub; import modelscope; "
        "import psutil; assert psutil.virtual_memory().total > 0; "
        "print(f'Python {version[0]}.{version[1]}; 9 modules')"
    )
    command = [str(venv_python), "-c", script]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60, env=_python_environment())
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            _format_process_failure(
                "Dependency preflight failed",
                venv_python,
                returncode=None,
                stdout="",
                stderr="",
                root_exception=exception_summary(exc),
            )
        ) from exc
    if result.returncode != 0:
        raise RuntimeError(
            _format_process_failure(
                "Dependency preflight failed",
                venv_python,
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
                root_exception=f"child preflight exited with code {result.returncode}",
            )
        )
    print(f"  dependency preflight OK: {(result.stdout or '').strip() or 'Python and 9 modules'}")


def _run_import_smoke(venv_python: Path, module: str, source_dir: Path | None = None) -> None:
    """Import one runtime module and expose the original failure details.

    ``app.cli`` must be imported from the installed content-addressed Runtime,
    never from the checkout or another ambient ``PYTHONPATH`` entry.

    :param venv_python: Python executable from the prepared virtual environment.
    :param module: Module name to import.
    :param source_dir: Installed Runtime source directory, required for ``app.cli``.
    :raises RuntimeError: If the import fails or resolves outside ``source_dir``.
    """
    env = _python_environment()
    cwd: str | None = None
    script = f"import {module}; print('  ok: {module}')"

    if module == "app.cli":
        if source_dir is None:
            raise RuntimeError("app.cli import smoke requires the installed Runtime source directory")
        resolved_source = source_dir.resolve()
        if not (resolved_source / "app" / "cli.py").is_file():
            raise RuntimeError(f"Installed Runtime is missing app/cli.py: {resolved_source}")
        env["PYTHONPATH"] = str(resolved_source)
        cwd = str(resolved_source)
        script = (
            "from pathlib import Path; import app.cli; "
            f"_expected = Path({str(resolved_source)!r}); "
            "_actual = Path(app.cli.__file__).resolve(); "
            "assert _actual.is_relative_to(_expected), "
            "f'app.cli loaded from unexpected path: {_actual}'; "
            "print('  ok: app.cli', _actual)"
        )

    try:
        result = subprocess.run(
            [str(venv_python), "-c", script],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
            cwd=cwd,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        details = exception_summary(exc)
        raise RuntimeError(f"Import smoke check failed for {module}:\n{details}") from exc

    output = (result.stdout or "").strip()
    print(redact_diagnostic(output) if output else f"  ok: {module}")


def _build_service_command(venv_python: Path, web_port: int) -> list[str]:
    """Build the loopback service command with the resolved launch-time port."""
    return [
        str(venv_python),
        "-c",
        "from app.cli import app; app()",
        "start",
        "--host",
        "127.0.0.1",
        "--port",
        str(web_port),
    ]


def _ensure_web_port_available(web_port: int) -> None:
    """在启动 Web 子进程前显式拒绝已占用的 loopback 端口。

    :param web_port: 已解析并校验的监听端口。
    :raises RuntimeError: 端口无法绑定时。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", web_port))
    except OSError as exc:
        raise RuntimeError(
            f"Web 端口 {web_port} 无法绑定（可能已被占用）。请在设置页修改端口并重启 Launcher。"
        ) from exc


def install_dependencies(
    venv_python: Path,
    app_root: Path,
    *,
    source_dir: Path | None = None,
    torch_runtime: str | None = None,
) -> None:
    """Install Python dependencies from ABI-specific lock file.

    :param venv_python: venv python path.
    :param app_root: app root dir.
    :param source_dir: Installed Runtime source used for the ``app.cli`` smoke check.
    """
    from blc_portable.launcher.torch_runtime import (
        choose_torch_runtime,
        expected_versions,
        install_lock,
        load_torch_runtime,
        save_torch_runtime,
        verify_torch_runtime,
    )

    lock_file = _find_lock_file(venv_python)
    saved_runtime = load_torch_runtime(app_root)
    needs_install = True
    installed: dict[str, str] = {}

    # Read installed metadata: pip freeze records direct wheel URLs instead of versions.
    # pip list includes bootstrap tools and preserves CUDA local-version suffixes.
    try:
        raw_inventory = _run_setup(
            [str(venv_python), "-m", "pip", "list", "--format=json"],
            stage="正在核对已安装的依赖",
            timeout=30,
            check=True,
            env=_python_environment(),
        ).stdout
        inventory = json.loads(raw_inventory)
        if not isinstance(inventory, list):
            raise ValueError("dependency inventory must be a list")
        for package in inventory:
            if (
                not isinstance(package, dict)
                or not isinstance(package.get("name"), str)
                or not isinstance(package.get("version"), str)
            ):
                raise ValueError("dependency inventory entry invalid")
            installed[re.sub(r"[-_.]+", "-", package["name"]).lower()] = package["version"]
        selected_runtime = choose_torch_runtime(lock_file, installed, saved=saved_runtime, requested=torch_runtime)
        missing = [
            f"{package}: expected {version}, got {installed.get(package)}"
            for package, version in expected_versions(lock_file, selected_runtime).items()
            if installed.get(package) != version
        ]
        if not missing:
            print("  dependencies already installed (version match)")
            needs_install = False
        else:
            print(f"  dependencies outdated or missing ({len(missing)}), re-installing...")
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise RuntimeError(
            f"dependency inventory failed; refusing to overwrite an unknown Torch runtime: {exception_summary(exc)}"
        ) from exc

    selected_runtime = choose_torch_runtime(lock_file, installed, saved=saved_runtime, requested=torch_runtime)
    print(f"  Torch runtime: {selected_runtime} (setting device=cuda alone does not install CUDA wheels)")

    if needs_install:
        # Install from lock file with mandatory hash verification
        print(f"  install deps (lock file: {lock_file.name})...")
        wheelhouse = _find_local_wheelhouse(app_root)
        if wheelhouse is not None:
            print(f"  local wheelhouse detected, enforcing offline install: {wheelhouse}")
            install_source_flags = ["--no-index", "--find-links", str(wheelhouse)]
            # 新 Full 复用 EXE 内的引导包，旧版完整离线目录仍能独立使用。
            bootstrap = _find_bootstrap_wheelhouse()
            if bootstrap is not None:
                install_source_flags.extend(["--find-links", str(bootstrap)])
        elif (app_root / "portable-python" / "python.exe").is_file():
            raise RuntimeError(
                "Full Bundle wheelhouse is missing or empty: "
                f"{app_root / WHEELS_DIR}\nRefusing to download dependencies from the network."
            )
        elif os.environ.get("PIP_NO_INDEX") == "1":
            install_source_flags = ["--no-index"]
        else:
            bootstrap_wheelhouse = _find_bootstrap_wheelhouse()
            if bootstrap_wheelhouse is None:
                raise RuntimeError(
                    "Lite bootstrap wheelhouse is missing. Re-download the official Lite executable; "
                    "source-only dependencies cannot be installed safely from PyPI sdists."
                )
            print(f"  embedded Lite bootstrap wheels: {bootstrap_wheelhouse}")
            install_source_flags = ["--find-links", str(bootstrap_wheelhouse)]
        offline = os.environ.get("BLC_OFFLINE") == "1" or os.environ.get("PIP_NO_INDEX") == "1"
        if selected_runtime != "cpu" and not offline:
            print("  CUDA wheels: official hash-locked URLs; other Full dependencies remain in the local wheelhouse")
        with install_lock(lock_file, selected_runtime, app_root, offline=offline) as requirements:
            _run_setup(
                [
                    str(venv_python),
                    "-m",
                    "pip",
                    "install",
                    "-r",
                    str(requirements),
                    "--require-hashes",
                    "--only-binary=:all:",
                ]
                + install_source_flags,
                check=True,
                timeout=1800 if selected_runtime != "cpu" else 600,
                stage=f"正在校验并安装依赖（{selected_runtime}）",
                env=_python_environment(),
            )

    # Always run one import/ABI preflight, including on subsequent launches
    # where package versions already match.  Provisioning dependencies are
    # part of the same root-cause report.
    print("  dependency preflight...")
    _run_dependency_preflight(venv_python)
    if source_dir is not None:
        _run_import_smoke(venv_python, "app.cli", source_dir)
    if torch_runtime is not None or selected_runtime != "cpu":
        verify_torch_runtime(venv_python, lock_file, selected_runtime, _python_environment(), source_dir=source_dir)
        save_torch_runtime(app_root, selected_runtime)
    print("  deps install complete")


# -- Model preparation ──────────────────────────────────────────────


def _provisioner_paths() -> tuple[Path, Path]:
    """Return import and configuration roots for the external provisioner."""
    if getattr(sys, "frozen", False):
        bundle_root = Path(sys._MEIPASS)  # type: ignore[attr-defined]
        source_root = bundle_root / "provisioner"
        config_root = bundle_root / "provisioner-config"
    else:
        portable_root = Path(__file__).resolve().parents[3]
        source_root = portable_root / "src"
        config_root = portable_root / "config"
    if not (source_root / "blc_portable" / "launcher" / "model_downloader.py").is_file():
        raise RuntimeError(f"Provisioning helper source is missing: {source_root}")
    if not (config_root / "model_sources.lock.json").is_file():
        raise RuntimeError(f"Provisioning model configuration is missing: {config_root}")
    return source_root, config_root


def prepare_models(
    venv_python: Path,
    app_root: Path,
    user_engine_pack_path: str | None = None,
    *,
    offline: bool = False,
    fallback_online: bool = False,
    repair: bool = False,
    optional_models: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Run all model provisioning in the managed virtual environment.

    The frozen launcher is only an orchestrator.  Third-party model SDKs and
    all provisioning code execute under ``venv_python`` after dependency
    installation has completed.

    :param venv_python: Managed virtual-environment interpreter.
    :param app_root: Portable application root.
    :param user_engine_pack_path: Optional explicitly selected Engine Pack.
    :param offline: Block online model downloads.
    :param fallback_online: Allow an invalid explicit pack to fall back online.
    :param repair: Verify all installed model hashes and replace damaged engines.
    :returns: Structured provisioning result.
    """
    pack_info = get_engine_pack_info()
    if pack_info is None:
        from blc_portable.engine_pack.manifest import ARCHIVE_FILENAME, ENGINE_PACK_VERSION

        pack_info = {
            "engine_pack_version": ENGINE_PACK_VERSION,
            "filename": ARCHIVE_FILENAME,
            "crc32": "",
            "sha256": "",
        }

    source_root, config_root = _provisioner_paths()
    command = [
        str(venv_python),
        "-m",
        "blc_portable.launcher.model_downloader",
        "--app-root",
        str(app_root.resolve()),
        "--config-dir",
        str(config_root.resolve()),
        "--expected-filename",
        str(pack_info["filename"]),
        "--expected-crc32",
        str(pack_info.get("crc32", "")),
        "--expected-sha256",
        str(pack_info.get("sha256", "")),
    ]
    for model in optional_models:
        command.extend(("--with-model", model))
    if user_engine_pack_path:
        command.extend(("--engine-pack", str(Path(user_engine_pack_path).resolve())))
    if offline:
        command.append("--offline")
    if fallback_online:
        command.append("--fallback-online")
    if repair:
        command.append("--repair")

    env = _python_environment()
    import_roots = [str(source_root.resolve()), str(config_root.resolve())]
    if not getattr(sys, "frozen", False):
        import_roots.append(str(Path(shared_file_locks.__file__).resolve().parent.parent))
    env["PYTHONPATH"] = os.pathsep.join(import_roots)
    env["BLC_MODEL_CONFIG_DIR"] = str(config_root.resolve())
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["BLC_MODEL_PROGRESS"] = "1"
    from blc_portable.launcher.progress import run_provisioner

    try:
        result = run_provisioner(
            command,
            cwd=str(app_root),
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            _format_process_failure(
                "Model provisioning helper failed",
                venv_python,
                returncode=None,
                stdout="",
                stderr="",
                root_exception=exception_summary(exc),
            )
        ) from exc

    stdout = result.stdout or ""
    stderr = result.stderr or ""
    result_prefix = "BLC_PROVISION_RESULT="
    root_prefix = "BLC_PROVISION_ROOT_EXCEPTION="
    result_line = next((line for line in reversed(stdout.splitlines()) if line.startswith(result_prefix)), "")
    root_line = next((line for line in reversed(stderr.splitlines()) if line.startswith(root_prefix)), "")
    visible_stdout = "\n".join(line for line in stdout.splitlines() if not line.startswith(result_prefix)).strip()
    visible_stderr = "\n".join(line for line in stderr.splitlines() if not line.startswith(root_prefix)).strip()
    from blc_portable.diagnostics import redact_diagnostic

    visible_stdout = redact_diagnostic(visible_stdout)
    visible_stderr = redact_diagnostic(visible_stderr)
    if result.returncode != 0:
        root_exception = (
            root_line.removeprefix(root_prefix) if root_line else f"child exited with code {result.returncode}"
        )
        raise RuntimeError(
            _format_process_failure(
                "Model provisioning helper failed",
                venv_python,
                returncode=result.returncode,
                stdout=visible_stdout,
                stderr=visible_stderr,
                root_exception=root_exception,
            )
        )
    if not result_line:
        raise RuntimeError(
            _format_process_failure(
                "Model provisioning helper returned no result",
                venv_python,
                returncode=result.returncode,
                stdout=visible_stdout,
                stderr=visible_stderr,
                root_exception="missing BLC_PROVISION_RESULT record",
            )
        )
    try:
        payload = json.loads(result_line.removeprefix(result_prefix))
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            _format_process_failure(
                "Model provisioning helper returned invalid JSON",
                venv_python,
                returncode=result.returncode,
                stdout=visible_stdout,
                stderr=visible_stderr,
                root_exception=exception_summary(exc),
            )
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Model provisioning helper result must be a JSON object")
    return payload


# -- Launch ──────────────────────────────────────────────────


def _pause_before_exit() -> None:
    """Pause for an interactive console without failing on closed stdin."""
    if sys.stdin is None or not sys.stdin.isatty():
        return
    print("Press Enter to exit...")
    try:
        input()
    except EOFError:
        pass


def _fail(msg: str) -> None:
    """Print error and exit。

    :param msg: 错误消息。
    """
    print()
    print("*" * 60)
    for line in msg.strip().split("\n"):
        print(f"  [Error] {line}")
    print("*" * 60)
    print()
    _pause_before_exit()
    sys.exit(1)


def _media_tools(app_root: Path, env: dict[str, str]) -> dict[str, Path | None]:
    """分别解析两个程序的位置，显式指定的文件缺失时不切换到另一份程序。"""
    settings = {key.upper(): value for key, value in dotenv_values(app_root / ".env", encoding="utf-8-sig").items()}
    result: dict[str, Path | None] = {}
    for name in ("ffmpeg", "ffprobe"):
        key = f"{name.upper()}_PATH"
        configured = (env.get(key) or settings.get(key) or name).strip()
        bundled = app_root / "bin" / f"{name}.exe"
        if configured.lower() in (name, f"{name}.exe") and bundled.is_file():
            result[key] = bundled
        elif configured != Path(configured).name:
            path = app_root / configured
            result[key] = path if path.is_file() else None
        else:
            search = env.get("PATH", "")
            resolved = shutil.which(configured, path=search)
            if not resolved and configured == name:
                resolved = shutil.which(f"{name}.exe", path=search)
            result[key] = Path(resolved).absolute() if resolved else None
    return result


def _run_doctor(app_root: Path) -> int:
    """Run System Diagnostics check。

    检查项:
    - Runtime 是否已安装
    - models/ 是否完整
    - Python/venv 可用性
    - 关键文件存在性
    - 校验信息完整性

    :param app_root: app root dir。
    """
    import platform

    print("=" * 60)
    print(f"  {APP_NAME} Doctor — System Diagnostics")
    print("=" * 60)
    print()

    checks_passed = 0
    checks_warned = 0
    checks_failed = 0

    def _check(
        name: str, condition: bool, detail: str = "", expected: str = "", actual: str = "", suggestion: str = ""
    ) -> None:
        nonlocal checks_passed, checks_warned, checks_failed
        if condition:
            status = "[PASS]"
            checks_passed += 1
        else:
            status = "[FAIL]"
            checks_failed += 1
        msg = f"  {status} {name}"
        if detail:
            msg += f": {detail}"
        print(msg)
        if not condition and expected:
            print(f"         expected: {expected}")
        if not condition and actual:
            print(f"         actual: {actual}")
        if not condition and suggestion:
            print(f"         suggestion: {suggestion}")

    def _warn(name: str, detail: str = "") -> None:
        nonlocal checks_warned
        checks_warned += 1
        print(f"  [WARN] {name}: {detail}")

    # 1. Runtime
    current = get_current_release_dir()
    _check("Runtime installed", current is not None, str(current) if current else "not installed")

    # 2. Payload
    try:
        manifest = get_payload_manifest()
        _check("Payload Manifest readable", True, f"v{manifest.get('portable_release_version')}")
    except RuntimeError:
        _check("Payload Manifest readable", False, "not readable")

    # 3. Engine Pack 信息
    ep = get_engine_pack_info()
    if ep is None:
        _warn("Engine Pack info embedded", "not embedded; an externally verified Engine Pack is supported")
    else:
        _check("Engine Pack info embedded", True)
        _check("Engine Pack CRC32 non-empty", bool(ep.get("crc32")), str(ep.get("crc32"))[:12])
        _check(
            "Engine Pack SHA-256 non-empty",
            bool(ep.get("sha256")),
            str(ep.get("sha256"))[:12] if ep.get("sha256") else "empty",
        )

    # 4. Python 可用
    pp = _find_portable_python(app_root)
    pp_version = _python_version(pp) if pp else None
    if pp is None:
        _warn("Portable Python", "not bundled (expected for Lite mode)")
    else:
        version_text = ".".join(str(part) for part in pp_version) if pp_version else "unreadable"
        _check(
            "Portable Python 3.11/3.12",
            pp_version in SUPPORTED_PYTHON_VERSIONS,
            f"{pp} ({version_text})",
        )

    py = _find_system_python()
    if py is None:
        _warn("System Python 3.11/3.12", "not found or unsupported")
    else:
        _check("System Python 3.11/3.12", True, str(py))

    compatible_python = pp if pp_version in SUPPORTED_PYTHON_VERSIONS else py
    _check(
        "Compatible Python runtime",
        compatible_python is not None,
        str(compatible_python) if compatible_python else "not found",
    )

    venv_python = app_root / ".venv" / "Scripts" / "python.exe"
    if venv_python.is_file():
        try:
            probe = subprocess.run(
                [
                    str(venv_python),
                    "-c",
                    "import json, sys, torch, torchaudio; "
                    "print(json.dumps({'python':sys.executable,'torch':str(torch.__version__),"
                    "'torch_cuda_build':torch.version.cuda,'torch_cuda_available':torch.cuda.is_available(),"
                    "'torchaudio':str(torchaudio.__version__)}))",
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
                env=_python_environment(),
            )
            _check("ASR actual runtime", True, probe.stdout.strip())
        except (OSError, subprocess.SubprocessError) as exc:
            _check(
                "ASR actual runtime",
                False,
                exception_summary(exc),
                suggestion="检查 .venv 依赖；device=cuda 不会自动安装 CUDA 版 PyTorch",
            )

    # 5. Models
    models_dir = app_root / "models"
    from blc_portable.engine_pack.installer import check_installed_models, selected_engines

    models_ok, model_errors = check_installed_models(models_dir, desired_engines=selected_engines(models_dir))
    _check("models", models_ok, "; ".join(model_errors) if model_errors else "current release verified")

    tools = _media_tools(app_root, _python_environment())
    for name in ("FFmpeg", "FFprobe"):
        key = f"{name.upper()}_PATH"
        program = tools[key]
        _check(name, program is not None, str(program) if program else f"未找到，请检查 {key}、bin 目录和 PATH")

    # 7. 平台信息
    print()
    print(f"  Python: {platform.python_version()}")
    print(f"  Platform: {platform.platform()}")
    print(f"  Architecture: {'x64' if sys.maxsize > 2**32 else 'x86'}")

    print()
    print(f"  Diagnostics complete: {checks_passed} PASS, {checks_warned} WARN, {checks_failed} FAIL")
    return 0 if checks_failed == 0 else 1


def _verify_installed_models(app_root: Path, optional_models: tuple[str, ...] = ()) -> None:
    """验证已安装模型完整性（per-file SHA-256 recompute）。

    :param app_root: app root dir。
    """
    from blc_portable.engine_pack.installer import _read_installed_manifest, check_installed_models, selected_engines

    models_dir = app_root / "models"
    installed = _read_installed_manifest(models_dir)

    if installed is None:
        print("  [FAIL] installed model manifest not found")
        sys.exit(1)

    print("=" * 60)
    print("  Model Integrity Verification")
    print("=" * 60)
    print(f"  Model set fingerprint: {installed.get('model_set_fingerprint', '<missing>')}")
    print(f"  installed at: {installed.get('installed_at')}")
    records = installed.get("engines", {})
    print(f"  engines: {sorted(records) if isinstance(records, dict) else '<invalid>'}")
    print()
    selected = selected_engines(models_dir, optional_models)
    ok, errors = check_installed_models(models_dir, full_rehash=True, desired_engines=selected)
    if not ok:
        for error in errors:
            print(f"  [FAIL] {error}")
        sys.exit(1)
    for engine in selected:
        engine_id = engine.engine_id
        info = records[engine_id]
        print(
            f"  [PASS] engine {engine_id}: {info.get('file_count', 0)} files, "
            f"fingerprint={str(info.get('content_fingerprint', ''))[:16]}..."
        )
    print(f"\n  [PASS] {len(selected)} selected engines verified by SHA-256")


def _repair_runtime(app_root: Path) -> Path:
    """强制从嵌入包重装，保留当前激活版本直至新版本通过校验。"""
    print("[Repair] Reinstalling Runtime from built-in Payload...")
    return install_source_from_payload(app_root)


def build_parser() -> argparse.ArgumentParser:
    """Build command-line argument parser。

    :returns: ArgumentParser 实例。
    """
    import argparse

    from blc_portable.launcher.torch_runtime import RUNTIMES

    parser = argparse.ArgumentParser(
        description=f"BiliLiveCut {VERSION} — Portable Launcher",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
    Launch:                  BiliLiveCut-Portable.exe
  Specify Engine Pack:      BiliLiveCut-Portable.exe --engine-pack ./BiliLiveCut-EnginePack.zip
    Offline:                 BiliLiveCut-Portable.exe --offline
    Verify models:           BiliLiveCut-Portable.exe --verify-models
    Doctor:                  BiliLiveCut-Portable.exe --doctor
  Repair damaged Runtime:             BiliLiveCut-Portable.exe --repair
    Version:                 BiliLiveCut-Portable.exe --version
""",
    )
    parser.add_argument(
        "--engine-pack", type=str, default=None, metavar="PATH", help="Specify local Engine Pack ZIP path"
    )
    parser.add_argument(
        "--with-model",
        action="append",
        choices=("qwen3_asr", "sensevoice"),
        default=[],
        help="Install an optional ASR model alongside Nano; repeat to select both.",
    )
    parser.add_argument(
        "--offline", action="store_true", help="Offline mode: block network model download (local Engine Pack only)"
    )
    parser.add_argument(
        "--fallback-online",
        action="store_true",
        help="Allow online download when Engine Pack validation fails (only with --engine-pack mode)",
    )
    parser.add_argument("--verify-runtime", action="store_true", help="Verify installed Runtime integrity")
    parser.add_argument(
        "--verify-models", action="store_true", help="Verify installed model integrity (per-file SHA-256)"
    )
    parser.add_argument("--repair", action="store_true", help="Repair mode: reinstall Runtime and models")
    parser.add_argument("--doctor", action="store_true", help="Run System Diagnostics check")
    parser.add_argument(
        "--torch-runtime",
        choices=RUNTIMES,
        help="安装并记住 Torch 运行时后退出；CUDA 大文件仅从官方锁定地址获取，--offline 时必须已有对应 wheel",
    )
    parser.add_argument("--version", action="store_true", help="Show version info and exit")
    return parser


def _service_http_ready(web_port: int) -> bool:
    """直接检查固定回环 HTTP，不为本地就绪检查加载代理或 TLS 环境。"""
    from http.client import HTTPConnection, HTTPException

    connection = HTTPConnection("127.0.0.1", web_port, timeout=1)
    try:
        connection.request("GET", "/auth/status")
        with connection.getresponse() as response:
            return response.status == 200
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def _wait_for_service_members(members: list[psutil.Process], *, timeout: float) -> None:
    """确认登记成员已停止执行，外部父进程持有的僵尸回收权不阻止恢复。"""
    import psutil

    _, pending = psutil.wait_procs(members, timeout=timeout)
    active: list[int] = []
    for member in pending:
        try:
            if member.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                active.append(member.pid)
        except psutil.NoSuchProcess:
            pass  # 成员在等待结束和状态读取之间退出。
    if active:
        raise RuntimeError(f"健康故障清理未确认，所属子进程仍在执行：{active}")


def _relay_console(output: BinaryIO, stop: ServiceStop) -> None:
    """子服务与启动器的控制台隔离，由启动器转发日志。"""
    with output:
        for line in output:
            if stop.close_deadline is None:
                try:
                    print(line.decode("utf-8", errors="replace"), end="", flush=True)
                except OSError:
                    if stop.close_deadline is None:
                        raise


def _run_service(command: list[str], *, env: dict[str, str], cwd: str) -> int:
    from config.service_restart import STARTUP_PROGRESS_ENV, startup_marker

    with service_signals() as stop, startup_marker() as progress:
        return _supervise_service(command, env={**env, STARTUP_PROGRESS_ENV: str(progress)}, cwd=cwd, stop=stop)


def _supervise_service(command: list[str], *, env: dict[str, str], cwd: str, stop: ServiceStop) -> int:
    """Portable 独占有限恢复预算；人工退出不重启，上一代清理失败不启动下一代。"""
    import psutil

    from app.core.process_spawn import spawn_owned
    from app.core.supervisor import remaining_shutdown, shutdown_scope
    from config.service_restart import (
        CLEANUP_UNCONFIRMED_EXIT,
        MANUAL_STOP_FAILED_EXIT,
        OUTER_SHUTDOWN_LIMIT_S,
        RESTART_OWNER_ENV,
        SERVICE_BIND_FAILED_EXIT,
        STARTUP_PROGRESS_ENV,
        UNRESPONSIVE_SHUTDOWN_LIMIT_S,
        RestartBudget,
        ServiceReadiness,
    )

    options: dict[str, int] = {}
    if os.name == "nt":
        # 新进程组仍会收到共享控制台的关闭事件，需隔离子服务的控制台。
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        if sys.stdout.isatty() or sys.stderr.isatty():
            options.update(stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            env = {**env, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    budget = RestartBudget()
    web_port = validate_web_port(env[WEB_PORT_ENV]) if WEB_PORT_ENV in env else None
    while True:
        if stop.requested:
            return 130
        progress_path = env.get(STARTUP_PROGRESS_ENV)
        readiness = ServiceReadiness(time.monotonic(), progress=Path(progress_path) if progress_path else None)
        process, tree = spawn_owned(
            command,
            env={**env, "_BLC_PARENT_STDIN": "1", RESTART_OWNER_ENV: "launcher"},
            cwd=cwd,
            stdin=subprocess.PIPE,
            **options,
        )
        manual_stop = False
        health_failed = False
        health_deadline: float | None = None
        health_members: list[psutil.Process] = []
        relay = None
        try:
            if process.stdout is not None:
                relay = threading.Thread(target=_relay_console, args=(process.stdout, stop), daemon=True)
                relay.start()
            next_probe = 0.0
            try:
                while process.poll() is None:
                    if stop.requested:
                        raise KeyboardInterrupt
                    if web_port is not None and time.monotonic() >= next_probe:
                        ready = _service_http_ready(web_port)
                        observed_at = time.monotonic()
                        budget.observe(ready=ready, now=observed_at)
                        if failure := readiness.observe(ready=ready, now=observed_at):
                            health_failed = True
                            health_deadline = observed_at + UNRESPONSIVE_SHUTDOWN_LIMIT_S
                            try:
                                health_members = psutil.Process(process.pid).children(recursive=True)
                            except psutil.NoSuchProcess:
                                pass
                            print(f"[ERROR] {failure}，开始有界回收所属服务进程。", flush=True)
                            assert process.stdin is not None
                            process.stdin.close()
                            stop.wait_for_exit(
                                process,
                                health_deadline - time.monotonic() - min(5.0, UNRESPONSIVE_SHUTDOWN_LIMIT_S / 2),
                            )
                            break
                        next_probe = time.monotonic() + 1
                    time.sleep(0.25)
            except KeyboardInterrupt:
                manual_stop = True
                stop.requested = True
                # 健康故障回收期间人工停止不能重新开始长时间业务等待。
                if not health_failed:
                    assert process.stdin is not None
                    process.stdin.close()
                    try:
                        stop.wait_for_exit(process, OUTER_SHUTDOWN_LIMIT_S)
                    except KeyboardInterrupt:
                        stop.force = True
            budget.ended()
        finally:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            cleanup_remaining = max(0.0, health_deadline - time.monotonic()) if health_deadline is not None else 10.0
            with shutdown_scope(cleanup_remaining):
                while True:
                    try:
                        tree.terminate()
                        process.wait(timeout=remaining_shutdown(5))
                        if health_members:
                            # POSIX 子服务各有独立进程组，需等其父死亡监管完成，不能只确认 console PID。
                            _wait_for_service_members(health_members, timeout=remaining_shutdown(5))
                        break
                    except KeyboardInterrupt:
                        manual_stop = True
            if relay is not None and relay.ident is not None:
                relay.join(timeout=2)
                if relay.is_alive():
                    raise RuntimeError("服务输出转发线程未退出")
        code = process.returncode
        # 外层健康检查超时也会关闭 stdin，仍应由本层按故障预算恢复。
        if code == MANUAL_STOP_FAILED_EXIT and not health_failed:
            print("[ERROR] 人工关闭期间后台收尾失败，已停止自动恢复，请检查服务日志。")
            return 1
        if manual_stop or stop.requested:
            return code if code is not None and code >= 0 else 130
        if health_failed and code == 0:
            code = 1
        if code in {0, CLEANUP_UNCONFIRMED_EXIT}:
            return code
        if code == SERVICE_BIND_FAILED_EXIT:
            print("[ERROR] 前端监听绑定失败，所属服务已关闭，请检查地址、端口占用及权限。")
            return 1
        delay = budget.failed()
        if delay is None:
            print("[ERROR] 服务连续异常退出，自动恢复预算已耗尽，请检查日志后重新启动。")
            return code if code is not None and code > 0 else 1
        print(f"[WARNING] 服务异常退出，{delay:g} 秒后恢复，第 {budget.failures} 次。")
        try:
            while delay > 0 and not stop.requested:
                interval = min(delay, 1.0)
                time.sleep(interval)
                delay -= interval
        except KeyboardInterrupt:
            return 130


def run_launcher(args: argparse.Namespace) -> int:
    """普通启动独占应用目录，诊断和校验模式继续保持只读入口。"""
    if args.doctor or args.verify_runtime or args.verify_models:
        return _run_launcher(args)
    try:
        with FileLock(get_app_root().resolve() / ".launcher.lock").acquire(timeout=0):
            return _run_launcher(args)
    except TimeoutError as exc:
        print(f"[ERROR] 当前目录已有 Launcher 正在运行：{exception_summary(exc)}")
        return 1


def _run_launcher(args: argparse.Namespace) -> int:
    """Execute launch flow。

    :param args: 解析后的命令行参数。
    :returns: 退出码 (0 成功, 非零失败)。
    """
    try:
        ep_path = Path(args.engine_pack).expanduser().resolve() if args.engine_pack else None
    except (OSError, RuntimeError) as exc:
        print(f"[ERROR] Cannot resolve --engine-pack path: {exception_summary(exc)}")
        return 1

    app_root = get_app_root()
    os.chdir(str(app_root))
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")

    print("=" * 60)
    print(f"  {APP_NAME} {VERSION} — Portable Launcher")
    print("=" * 60)
    print(f"  Working dir: {app_root}")
    print("  GitHub requests: 0 (source from built-in Payload)")
    print()

    installation = ExitStack()
    try:
        # --engine-pack and --fallback-online validation
        if args.fallback_online and not args.engine_pack:
            print("[ERROR] --fallback-online requires --engine-pack PATH")
            return 1

        if ep_path is not None:
            if not ep_path.exists():
                print(f"[ERROR] Engine Pack not found: {ep_path}")
                return 1
            if not ep_path.is_file():
                print(f"[ERROR] Engine Pack path is not a file: {ep_path}")
                return 1

        # --doctor 模式
        if args.doctor:
            return _run_doctor(app_root)

        # --verify-runtime 模式
        if args.verify_runtime:
            from blc_portable.runtime.verifier import verify_runtime_files

            ok, errors = verify_runtime_files(app_root)
            if errors:
                for e in errors:
                    print(f"  [FAIL] {e}")
            if ok:
                print("\n  [PASS] Runtime verification: PASS")
            else:
                print("\n  [FAIL] Runtime verification: FAIL")
            return 0 if ok else 1

        # --verify-models 模式
        if args.verify_models:
            _verify_installed_models(app_root, tuple(args.with_model))
            return 0

        installation.enter_context(FileLock(app_root.resolve() / ".service.lock").acquire(timeout=0))
        launcher_config = load_launcher_config(app_root, warn=lambda message: print(f"  [WARNING] {message}"))
        web_port = launcher_config.web_port
        _ensure_web_port_available(web_port)

        # --offline 模式: blocking network requests
        if args.offline:
            os.environ["BLC_OFFLINE"] = "1"
            os.environ["PIP_NO_INDEX"] = "1"
            print("  [OFFLINE] Offline mode enabled -- all network requests blocked")

        # 1. ensure persistent data dirs
        ensure_data_dirs(app_root)

        # 2. check/install Runtime
        source_dir = _repair_runtime(app_root) if args.repair else get_current_release_dir()
        if source_dir is None:
            print("[1/6] Installing source from built-in Payload...")
            source_dir = install_source_from_payload(app_root)
            print()
        else:
            print(f"[1/6] Runtime ready: {source_dir}")
            print()

        # 3. 确保 .env
        print("[2/6] Config file...")
        ensure_env(app_root, source_dir)
        print()

        # 4. Prepare virtual environment
        print("[3/6] Python environment...")
        venv_python = prepare_venv(app_root)
        print()

        # 5. Dependency install (from ABI-specific lock file)
        print("[4/6] Dependency install...")
        requested_torch = getattr(args, "torch_runtime", None)
        if requested_torch is not None:
            install_dependencies(venv_python, app_root, source_dir=source_dir, torch_runtime=requested_torch)
            print("Torch 运行时已安装并保存；请在设置中心选择 ASR 设备，再启动服务。")
            return 0
        install_dependencies(venv_python, app_root, source_dir=source_dir)
        print()

        # 6. 模型准备
        print("[5/6] Model preparation...")
        model_result = prepare_models(
            venv_python,
            app_root,
            str(ep_path) if ep_path is not None else None,
            offline=args.offline,
            fallback_online=args.fallback_online,
            repair=args.repair,
            optional_models=tuple(args.with_model),
        )
        model_source = model_result.get("source", "unknown")
        network_reqs = model_result.get("network_requests", 0)
        print(f"  Model source: {model_source} (network requests: {network_reqs})")
        print()

        # 7. 启动 Web
        print("[6/6] Starting Web console...")
        _ensure_web_port_available(web_port)
        print()
        print("=" * 60)
        print(f"  Browser will open: http://127.0.0.1:{web_port}")
        print("  Press Ctrl+C to stop")
        print("=" * 60)
        print()

        env = _python_environment()
        for key, program in _media_tools(app_root, env).items():
            if program is None:
                print(f"[WARN] 未找到媒体工具，请检查 {key}、bin 目录和 PATH。")
            else:
                env[key] = str(program)

        env["BLC_PORTABLE"] = "1"
        env[APP_ROOT_ENV] = str(app_root)
        env[WEB_PORT_ENV] = str(web_port)
        env["BLC_SOURCE_DIR"] = str(source_dir)
        env["PYTHONPATH"] = str(source_dir)

        # 保留外部模型、平台和下载使用的代理；API 启动时合并本地 NO_PROXY。

        models_dir = app_root / "models"
        if models_dir.exists():
            env["BLC_MODELS_DIR"] = str(models_dir)

        # 安装锁交给 API；Launcher 自身的锁继续覆盖整个服务运行期。
        installation.close()
        returncode = _run_service(_build_service_command(venv_python, web_port), env=env, cwd=str(app_root))
        if returncode != 0:
            print(f"[ERROR] Web 服务在 127.0.0.1:{web_port} 启动或运行失败（exit={returncode}）。")
        return returncode

    except KeyboardInterrupt:
        print("\nService stopped")
        return 0
    except Exception as exc:
        print("\nService exited with error:")
        details = exception_summary(exc)
        for frame in traceback.extract_tb(exc.__traceback__):
            details += f"\n  {frame.filename}:{frame.lineno} in {frame.name}"
        details = redact_diagnostic(details)
        print(details)
        try:
            log_dir = app_root / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / "launcher-error.log"
            log_path.write_text(details + "\n", encoding="utf-8")
            print(f"诊断已保存: {log_path}")
        except OSError as log_error:
            print(f"无法保存启动诊断: {exception_summary(log_error)}")
        print()
        _pause_before_exit()
        return 1
    finally:
        installation.close()


def main(argv: Sequence[str] | None = None) -> int:
    """主入口 — importable and testable callable entrypoint。

    :param argv: 命令行参数列表 (None 使用 sys.argv)。
    :returns: 退出码 (0 成功, 非零失败)。
    """
    configure_console_encoding()
    parser = build_parser()

    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        # argparse 内置 help/error 处理already printed message
        return int(str(e)) if str(e) else 0

    # --version separate handling (不进入 run_launcher 的heavy startup flow)
    if args.version:
        print(f"BiliLiveCut Portable {VERSION}")
        print(f"Release Version: {RELEASE_VERSION}")
        print(f"Source Commit: {SOURCE_COMMIT_SHORT}")
        try:
            manifest = get_payload_manifest()
            print(f"Payload SHA256: {manifest.get('payload_sha256', 'N/A')[:32]}")
        except RuntimeError:
            print("Payload SHA256: (unreadable)")
        pack_info = get_engine_pack_info()
        if pack_info:
            print(f"Engine Pack: {pack_info.get('engine_pack_version', 'N/A')} CRC32={pack_info.get('crc32', 'N/A')}")
        return 0

    return run_launcher(args)


if __name__ == "__main__":
    raise SystemExit(main())
