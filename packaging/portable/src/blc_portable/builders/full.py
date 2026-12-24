"""Portable Full bundle build script.

Output: BiliLiveCut-Portable-Full-{version}-x64.zip
Contents: launcher, Portable Python, offline wheels including Silero VAD, FFmpeg and FFprobe.

ASR weights come from a verified installation, a compatible Engine Pack or an online download.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
import zlib
from pathlib import Path

from blc_portable.console import configure_console_encoding
from blc_portable.payload.manifest import RELEASE_VERSION as RELEASE_VERSION
from blc_portable.project_license import PROJECT_LICENSE_ID, PROJECT_LICENSE_PATH, project_license_sha256

PORTABLE_DIR = Path(__file__).resolve().parent.parent.parent.parent
PROJECT_ROOT = PORTABLE_DIR.parent.parent
DIST_DIR = PORTABLE_DIR / "dist" / "full"
LITE_DIR = PORTABLE_DIR / "dist" / "lite"
PAYLOAD_DIR = PORTABLE_DIR / "dist" / "payload"
RESOURCES_DIR = PORTABLE_DIR / "resources"

FULL_NAME = f"BiliLiveCut-Portable-Full-{RELEASE_VERSION}-x64"


def _compute_archive_hashes(path: Path) -> tuple[str, str]:
    """流式计算发布制品的 SHA-256 和 CRC32，避免将大文件整体读入内存。"""
    sha256 = hashlib.sha256()
    crc32 = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha256.update(chunk)
            crc32 = zlib.crc32(chunk, crc32)
    return sha256.hexdigest(), f"{crc32 & 0xFFFFFFFF:08X}"


def _load_production_engine_pack_crc32(info_path: Path) -> str:
    """Return the CRC32 only when metadata describes a production Engine Pack."""
    if not info_path.exists():
        return ""

    info = json.loads(info_path.read_text(encoding="utf-8"))
    if info.get("artifact_class") != "production":
        return ""

    crc32 = str(info.get("crc32", "")).strip().upper()
    if not crc32:
        raise RuntimeError("Production Engine Pack metadata is missing crc32")
    return crc32


def _copy_python(source: Path, target: Path) -> None:
    """Stage a relocatable interpreter without the build host's development environment."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        relative = Path(directory).relative_to(source).as_posix().lower()
        skipped = set()
        for name in names:
            key = name.lower()
            if key == "__pycache__" or key.endswith((".pyc", ".pyo")):
                skipped.add(name)
            elif relative == "." and (key in {"doc", "include", "libs"} or re.fullmatch(r"python-.*-amd64\.exe", key)):
                skipped.add(name)
            elif relative == "lib" and key in {"test", "turtledemo"}:
                skipped.add(name)
            elif relative == "lib/site-packages" and key not in {"pip", "readme.txt"}:
                if not re.fullmatch(r"pip-.*\.dist-info", key):
                    skipped.add(name)
            elif relative == "scripts" and not re.fullmatch(r"pip(?:3(?:\.1[12])?)?\.exe", key):
                skipped.add(name)
        return skipped

    shutil.copytree(source, target, ignore=ignore)


def _copy_runtime_wheels(source: Path, target: Path, exe_sha256: str) -> int:
    """Validate both ABI locks and omit only wheels authenticated in the paired Lite EXE."""
    locks = PORTABLE_DIR / "locks"
    lite = json.loads((LITE_DIR / "build-manifest.json").read_text(encoding="utf-8"))
    entries = json.loads((locks / "bootstrap-wheels.json").read_text(encoding="utf-8"))
    embedded = {entry["wheel_filename"]: entry["wheel_sha256"] for entry in entries}
    if lite.get("artifact_sha256") != exe_sha256 or not embedded or lite.get("bootstrap_wheels") != embedded:
        raise RuntimeError("Lite EXE or bootstrap wheels do not match the Lite build manifest")

    expected: dict[str, str] = {}
    for abi in ("311", "312"):
        lock = locks / f"requirements-runtime-py{abi}-win-x64.lock"
        data = lock.read_bytes()
        if hashlib.sha256(data).hexdigest() != lite.get("runtime_locks", {}).get(lock.name):
            raise RuntimeError(f"Lite runtime lock mismatch: {lock.name}")
        selected: dict[str, str] = {}
        for line in data.decode("utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(r"[a-z0-9.-]+==\S+ --hash=sha256:([0-9a-f]{64})  # ([^/\\:\s]+\.whl)", line)
            if not match:
                raise RuntimeError(f"Invalid wheel entry in {lock.name}: {line}")
            digest, name = match.groups()
            if name in selected or expected.setdefault(name, digest) != digest:
                raise RuntimeError(f"Duplicate or conflicting wheel in {lock.name}: {name}")
            selected[name] = digest
        if not embedded.items() <= selected.items():
            raise RuntimeError(f"Bootstrap wheels do not match {lock.name}")

    actual = {path.name for path in source.glob("*.whl")}
    if actual != expected.keys():
        raise RuntimeError(
            f"Wheel set mismatch: missing={sorted(expected.keys() - actual)}, extra={sorted(actual - expected.keys())}"
        )
    target.mkdir(parents=True)
    for name, digest in expected.items():
        wheel = source / name
        if name not in embedded:
            shutil.copy2(wheel, target / name)
            wheel = target / name
        with wheel.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise RuntimeError(f"Wheel hash mismatch: {name}")
    return len(expected) - len(embedded)


def build_full_bundle() -> Path:
    """Build Portable Full offline bundle.

    Full bundle must contain:
    - BiliLiveCut-Portable.exe (Lite EXE)
    - portable-python/ (relocatable Python runtime with venv support)
    - vendor/wheels/ (offline dependency packages)
    - bin/ffmpeg.exe, bin/ffprobe.exe
    - README.txt, LICENSE.txt, checksums.json

    The build manifest and checksum lists are written alongside the ZIP.

    :returns: Path to generated ZIP file.
    :raises RuntimeError: When critical components are missing.
    """
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print(f"  BiliLiveCut Portable Full {RELEASE_VERSION}")
    print("=" * 60)

    license_sha256 = project_license_sha256()

    # 确保 Lite EXE 存在
    lite_exe_name = f"BiliLiveCut-Portable-Lite-v{RELEASE_VERSION}-x64.exe"
    lite_path = LITE_DIR / lite_exe_name
    if not lite_path.exists():
        raise RuntimeError(f"Lite EXE not found: {lite_path}\nBuild it first: python build_exe.py")
    print(f"  EXE: {lite_path.stat().st_size / 1024 / 1024:.1f} MB")

    # 验证必须的离线组件
    missing: list[str] = []

    portable_py = PROJECT_ROOT / "portable-python" / "python.exe"
    if not portable_py.exists():
        missing.append("portable-python/python.exe (prepare Portable Python first)")

    wheels_dir = PROJECT_ROOT / "vendor" / "wheels"
    if not any(wheels_dir.glob("*.whl")):
        missing.append("vendor/wheels/ (no .whl files -- offline install will not work)")

    for tool_name in ("ffmpeg.exe", "ffprobe.exe"):
        if not (PROJECT_ROOT / "bin" / tool_name).is_file():
            missing.append(f"bin/{tool_name}")

    if missing:
        is_fixture = os.environ.get("BLC_FIXTURE_BUILD") == "1"
        if is_fixture:
            print("\n  [WARNING] Full offline bundle is missing (fixture mode, continuing):")
            for m in missing:
                print(f"    - {m}")
        else:
            raise RuntimeError(
                "Full build FAILED — missing components:\n  "
                + "\n  ".join(missing)
                + "\nFull offline bundle prerequisites:"
                + "\n  1. portable-python/ directory (Python 3.11/3.12)"
                + "\n  2. vendor/wheels/ directory (offline Wheels)"
                + "\n  3. bin/ffmpeg.exe and bin/ffprobe.exe"
            )

    # 读取 Engine Pack 信息 (如有)
    ep_info_path = RESOURCES_DIR / "engine_pack_info.json"
    engine_pack_crc32 = _load_production_engine_pack_crc32(ep_info_path)
    if engine_pack_crc32:
        print(f"  Engine Pack CRC32: {engine_pack_crc32 or '(empty)'}")
    elif ep_info_path.exists():
        print("  Engine Pack CRC32: omitted (non-production metadata)")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        bundle = tmp / FULL_NAME
        bundle.mkdir(parents=True)

        # 复制 EXE
        shutil.copy2(lite_path, bundle / "BiliLiveCut-Portable.exe")
        with (bundle / "BiliLiveCut-Portable.exe").open("rb") as stream:
            exe_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        print("  [OK] Copied EXE")

        shutil.copy2(PROJECT_LICENSE_PATH, bundle / "LICENSE.txt")
        print("  [OK] Copied project LICENSE.txt")

        # 复制 portable-python (如果存在)
        if portable_py.is_file():
            pp_dst = bundle / "portable-python"
            _copy_python(portable_py.parent, pp_dst)
            py_count = sum(1 for _ in pp_dst.rglob("*.exe") if _.is_file())
            print(f"  [OK] Copied portable-python ({py_count} executables)")
        else:
            print("  [SKIP] portable-python not found")

        # 复制 vendor/wheels (如果存在)
        if any(wheels_dir.glob("*.whl")):
            wh_count = _copy_runtime_wheels(wheels_dir, bundle / "vendor" / "wheels", exe_sha256)
            print(f"  [OK] Copied {wh_count} wheels, reusing bootstrap wheels in Lite EXE")
        else:
            print("  [SKIP] vendor/wheels not found")

        # 复制 FFmpeg (如果存在)
        for tool_name in ("ffmpeg.exe", "ffprobe.exe"):
            tool_src = PROJECT_ROOT / "bin" / tool_name
            if tool_src.is_file():
                tool_dst = bundle / "bin"
                tool_dst.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tool_src, tool_dst / tool_name)
                print(f"  [OK] Copied {tool_name}")
            else:
                print(f"  [SKIP] {tool_name} not found")

        # README
        import datetime

        readme = bundle / "README.txt"
        readme.write_text(
            f"""\
BiliLiveCut Portable Full {RELEASE_VERSION}
============================================

Offline runtime and dependencies. ASR weights are supplied separately.

Compared to Lite:
  - Built-in relocatable Python with venv support (no system Python required)
  - Built-in offline Wheels (no network for dependency install)
  - Silero VAD included in the runtime dependencies
  - Built-in FFmpeg/FFprobe (no system FFmpeg required)

Local speech models:
  - Fun-ASR-Nano-2512 is the default. Qwen3-ASR-0.6B and SenseVoice-Small are optional.
  - The launcher reuses verified models. Missing weights require a compatible Engine Pack
    or an online download.
  - Place a trusted, content-compatible BiliLiveCut-EnginePack-*.zip next to EXE.
    Release provenance may differ. Schema, model identity, revisions and every
    file hash must pass; archive digest calculation alone is not verification.
  - For offline setup, run BiliLiveCut-Portable.exe --offline --engine-pack "path-to-pack.zip"
    with the path to your compatible pack.

File structure:
  BiliLiveCut-Portable.exe    # Launcher (double-click to run)
  portable-python/            # Relocatable Python runtime with venv support
  vendor/wheels/              # Offline packages paired with bootstrap wheels in the EXE
  bin/                        # FFmpeg/FFprobe
  LICENSE.txt                 # BiliLiveCut project MIT License

First launch:
  Double-click BiliLiveCut-Portable.exe
  -> Extract source code from built-in Payload
  -> Detect portable-python
  -> Install dependencies (--no-index, vendor/wheels plus wheels from the EXE)
  -> Verify selected models and prepare missing weights from the pack or online
  -> Start web console

Default locations:
  storage/blc.db  SQLite database (overridden by DATABASE_URL)
  storage/        Recording files and clips
  models/         Installed speech models
  logs/           Log files
  .env            Configuration file

Source:
  Source baseline commit: [see checksums.json]
  Release version: {RELEASE_VERSION}
  Project license: MIT (Copyright (c) 2026 StarGazerQQD)
  Build time: {datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
""",
            encoding="utf-8",
        )

        # checksums.json
        manifest_path = PAYLOAD_DIR / "payload_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        checksums = {
            "release_version": RELEASE_VERSION,
            "source_commit": manifest["core_source_commit"],
            "exe_sha256": exe_sha256,
            "engine_pack_crc32": engine_pack_crc32,
            "project_license": PROJECT_LICENSE_ID,
            "project_license_sha256": license_sha256,
        }
        (bundle / "checksums.json").write_text(json.dumps(checksums, ensure_ascii=False, indent=2), encoding="utf-8")

        # 打包 ZIP
        zip_path = DIST_DIR / f"{FULL_NAME}.zip"
        with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(bundle.rglob("*")):
                if p.is_file():
                    rel = p.relative_to(tmp).as_posix()
                    zf.write(p, rel)

        # 生成 build-manifest.json 和 SHA256SUMS
        zip_sha256, zip_crc32 = _compute_archive_hashes(zip_path)
        build_manifest = {
            "release_version": RELEASE_VERSION,
            "source_commit": manifest["core_source_commit"],
            "source_commit_short": manifest["core_source_commit_short"],
            "builder_commit": manifest["builder_commit"],
            "architecture": "x64",
            "artifact_type": "full",
            "payload_sha256": manifest["payload_sha256"],
            "artifact_sha256": zip_sha256,
            "artifact_crc32": zip_crc32,
            "engine_pack_crc32": engine_pack_crc32,
            "project_license": PROJECT_LICENSE_ID,
            "project_license_sha256": license_sha256,
        }

        (DIST_DIR / "build-manifest.json").write_text(
            json.dumps(build_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (DIST_DIR / "SHA256SUMS.txt").write_text(f"{zip_sha256}  {FULL_NAME}.zip\n", encoding="utf-8")
        (DIST_DIR / "CRC32SUMS.txt").write_text(f"{zip_crc32}  {FULL_NAME}.zip\n", encoding="utf-8")

        print(f"\n  [OK] {zip_path.name} ({zip_path.stat().st_size / 1024 / 1024:.1f} MB)")
        print(f"  SHA256: {zip_sha256[:32]}")
        print(f"  CRC32: {zip_crc32}")

    return zip_path


def main() -> int:
    """Entry point -- called by thin wrapper.

    :returns: 0 on success, 1 on failure.
    """
    configure_console_encoding()
    try:
        build_full_bundle()
        return 0
    except SystemExit as e:
        return int(str(e)) if str(e) else 0
    except Exception as exc:
        try:
            print(f"[Error] {exc}")
        except UnicodeEncodeError:
            print(f"[Error] {exc!r}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
