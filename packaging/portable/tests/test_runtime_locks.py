"""Portable runtime lock and offline release workflow contracts."""

from __future__ import annotations

import re
import runpy
from pathlib import Path

_portable_dir = Path(__file__).resolve().parent.parent
_repo_root = _portable_dir.parent.parent
_lock_dir = _portable_dir / "locks"
_entry_pattern = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9.-]*)==(?P<version>\S+) "
    r"--hash=sha256:(?P<sha256>[0-9a-f]{64})  # (?P<wheel>\S+\.whl)$"
)


def _canonicalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _load_lock(abi: str) -> dict[str, tuple[str, str, str]]:
    path = _lock_dir / f"requirements-runtime-{abi}-win-x64.lock"
    lines = path.read_text(encoding="utf-8").splitlines()
    entries: dict[str, tuple[str, str, str]] = {}
    for line in lines:
        if not line or line.startswith("#"):
            continue
        match = _entry_pattern.fullmatch(line)
        assert match, f"Invalid strict-hash lock entry in {path.name}: {line}"
        name = match.group("name")
        assert name not in entries, f"Duplicate package in {path.name}: {name}"
        entries[name] = (match.group("version"), match.group("sha256"), match.group("wheel"))

    package_header = next(line for line in lines if line.startswith("# Packages:"))
    assert int(package_header.partition(":")[2]) == len(entries)
    assert list(entries) == sorted(entries), f"{path.name} must be sorted by canonical package name"
    return entries


def _direct_requirement_names() -> set[str]:
    names = set()
    for raw_line in (_lock_dir / "requirements-runtime.in").read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line:
            name = line.partition("==")[0].split("[", 1)[0]
            names.add(_canonicalize(name))
    return names


def test_runtime_locks_are_complete_and_strict() -> None:
    py311 = _load_lock("py311")
    py312 = _load_lock("py312")

    assert len(py311) == 119
    assert len(py312) == 118
    assert set(py311) == set(py312) | {"audioread"}
    assert "audioread" not in py312
    assert _direct_requirement_names() <= set(py312)
    assert py311["numpy"][0] == "2.4.6"
    assert py312["numpy"][0] == "2.5.5"


def test_local_asr_closure_uses_standalone_vad() -> None:
    for target in ("py311", "py312"):
        packages = _load_lock(target)
        assert {"silero-vad", "onnxruntime", "funasr", "transformers"} <= packages.keys()
        assert {"nvidia-cublas-cu12", "nvidia-cuda-nvrtc-cu12", "ctranslate2", "faster-whisper"}.isdisjoint(packages)


def test_runtime_locks_cover_core_application_imports() -> None:
    required = {
        "brotli",
        "fastapi",
        "loguru",
        "numpy",
        "onnxruntime",
        "openai",
        "pip",
        "playwright",
        "qrcode",
        "psutil",
        "pydantic-settings",
        "pyyaml",
        "rich",
        "sentencepiece",
        "sqlmodel",
        "tokenizers",
        "torch",
        "torchaudio",
        "click",
        "uvicorn",
    }
    assert required <= _direct_requirement_names()


def test_runtime_locks_keep_security_upgrades_pinned() -> None:
    expected = {
        "brotli": "1.2.1",
        "cryptography": "51.0.1",
        "fastapi": "0.165.1",
        "silero-vad": "6.3",
        "filelock": "4.3.2",
        "funasr": "1.4.29",
        "hydra-core": "1.3.8",
        "huggingface-hub": "2.5.0",
        "jinja2": "3.1.6",
        "modelscope": "1.40.3",
        "msgpack": "1.2.4",
        "openai": "3.63.0",
        "pip": "26.3",
        "pydantic": "2.14.4",
        "python-dotenv": "1.2.4",
        "python-multipart": "0.0.34",
        "setuptools": "84.2.1",
        "sqlmodel": "0.0.50",
        "starlette": "1.10.0",
        "torch": "2.14.1",
        "torchaudio": "2.11.0",
        "urllib3": "2.8.0",
        "uvicorn": "0.55.0",
        "websockets": "17.4",
    }
    py311 = _load_lock("py311")
    py312 = _load_lock("py312")

    assert {name: py311[name][0] for name in expected} == expected
    assert {name: py312[name][0] for name in expected} == expected
    for target in (py311, py312):
        assert {"orjson", "aiofiles"}.isdisjoint(target)


def test_runtime_locks_do_not_cross_contaminate_cpython_abis() -> None:
    py311 = _load_lock("py311")
    py312 = _load_lock("py312")

    assert not any("cp312" in wheel for _version, _sha, wheel in py311.values())
    assert not any("cp311-cp311" in wheel for _version, _sha, wheel in py312.values())


def test_source_only_wheel_hashes_are_part_of_both_locks() -> None:
    script = runpy.run_path(str(_repo_root / "scripts" / "build_portable_runtime_wheels.py"))
    source_wheels = script["SOURCE_WHEELS"]
    py311 = _load_lock("py311")
    py312 = _load_lock("py312")

    assert len(source_wheels) == 4
    for package in source_wheels:
        name = _canonicalize(package.wheel_filename.split("-", 1)[0])
        assert package.source_sha256 and len(package.source_sha256) == 64
        assert package.wheel_sha256 and len(package.wheel_sha256) == 64
        assert py311[name][1] == package.wheel_sha256
        assert py312[name][1] == package.wheel_sha256


def test_release_workflow_performs_real_offline_installs() -> None:
    workflow = (_repo_root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    assert "scripts/build_portable_runtime_wheels.py" in workflow
    assert workflow.count("--require-hashes") >= 3
    assert workflow.count("--no-index") >= 1
    assert 'portable-python\\python.exe" -m venv' in workflow
    assert '& "$root\\BiliLiveCut-Portable.exe" --offline --torch-runtime cpu' in workflow
    assert "Full Bundle launcher dependency install failed" in workflow
    assert "Full bundle offline installation OK" in workflow
    assert workflow.count("assert m.version('pip') == '26.3'") >= 2
