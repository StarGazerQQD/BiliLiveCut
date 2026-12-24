"""Portable Lite 构建脚本 — 将 Launcher + Payload + Engine Pack Info 编译为单个 EXE。

用法:
    python build_exe.py  # 复用已有 Payload；缺失时自动构建
    python build_exe.py --without-engine-pack  # 官方 GitHub Release 模式

CI 环境:
    设置 BLC_FIXTURE_BUILD=1 可跳过 Engine Pack 校验 (仅 PR/CI 快速测试)。
    正式 Release 禁止使用任何 bypass 环境变量，必须嵌入完整 Engine Pack 元数据。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import zlib
from pathlib import Path

from blc_portable.builders import FROZEN_EXCLUDES, PROVISIONER_SOURCES
from blc_portable.console import configure_console_encoding
from blc_portable.engine_pack.schema import SCHEMA_VERSION as ENGINE_PACK_SCHEMA_VERSION
from blc_portable.engine_pack.schema import ExternalMetadata
from blc_portable.model_lock import compute_model_lock_sha256
from blc_portable.payload.manifest import RELEASE_VERSION as RELEASE_VERSION
from blc_portable.payload.manifest import validate_manifest
from blc_portable.project_license import PROJECT_LICENSE_ID, project_license_sha256

PORTABLE_DIR = Path(__file__).resolve().parent.parent.parent.parent
PROJECT_ROOT = PORTABLE_DIR.parent.parent
SPEC_FILE = PORTABLE_DIR / "specs" / "portable_launcher.spec"
DIST_DIR = PORTABLE_DIR / "dist" / "lite"
PAYLOAD_DIR = PORTABLE_DIR / "dist" / "payload"
MANIFEST_PATH = PAYLOAD_DIR / "payload_manifest.json"
RESOURCES_DIR = PORTABLE_DIR / "resources"
ENGINE_PACK_INFO_PATH = RESOURCES_DIR / "engine_pack_info.json"
BOOTSTRAP_WHEELS_DIR = PORTABLE_DIR / "dist" / "bootstrap-wheels"
BOOTSTRAP_WHEELS_CONFIG = PORTABLE_DIR / "locks" / "bootstrap-wheels.json"


def check_bootstrap_wheels(wheel_dir: Path = BOOTSTRAP_WHEELS_DIR) -> dict[str, str]:
    """Verify and return the minimal wheel set embedded for Lite installation."""
    entries = json.loads(BOOTSTRAP_WHEELS_CONFIG.read_text(encoding="utf-8"))
    expected = {str(entry["wheel_filename"]): str(entry["wheel_sha256"]) for entry in entries}
    actual = {path.name: path for path in wheel_dir.glob("*.whl")} if wheel_dir.is_dir() else {}
    if set(actual) != set(expected):
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        raise RuntimeError(f"Lite bootstrap wheel set mismatch: missing={missing}, extra={extra}")

    for filename, expected_hash in expected.items():
        digest = hashlib.sha256(actual[filename].read_bytes()).hexdigest()
        if digest != expected_hash:
            raise RuntimeError(
                f"Lite bootstrap wheel hash mismatch for {filename}: expected {expected_hash}, got {digest}"
            )

    print(f"  Lite bootstrap wheels OK: {len(expected)} files")
    return expected


def _verify_frozen_contents(exe: Path, expected: dict[str, str]) -> None:
    """Verify that Full can rely on the actual wheels stored in the frozen launcher."""
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(exe))
    pyz = archive.open_embedded_archive("PYZ.pyz")
    unexpected = {name.partition(".")[0] for name in pyz.toc}.intersection(FROZEN_EXCLUDES)
    if unexpected:
        raise RuntimeError(f"Unexpected frozen runtime packages: {sorted(unexpected)}")
    root = Path("provisioner/blc_portable")
    sources = {Path(key).relative_to(root).as_posix() for key in archive.toc if root in Path(key).parents}
    if sources != set(PROVISIONER_SOURCES):
        raise RuntimeError(f"Provisioner source mismatch: {sorted(sources.symmetric_difference(PROVISIONER_SOURCES))}")
    embedded = {
        Path(name).name: hashlib.sha256(archive.extract(name)).hexdigest()
        for name in archive.toc
        if Path(name).parent == Path("bootstrap-wheels") and name.endswith(".whl")
    }
    if not expected or embedded != expected:
        raise RuntimeError("Frozen Lite bootstrap wheels do not match the verified inputs")
    for path in BOOTSTRAP_WHEELS_CONFIG.parent.glob("requirements-*-win-x64.lock"):
        if archive.extract(str(Path("locks") / path.name)) != path.read_bytes():
            raise RuntimeError(f"Frozen runtime lock mismatch: {path.name}")


def build_payload_if_needed() -> dict[str, object]:
    """检查新建及复用的载荷，并返回与 ZIP 一起校验过的清单。"""
    payload = PAYLOAD_DIR / "source_payload.zip"
    if not MANIFEST_PATH.exists() or not payload.exists():
        print("[build_exe] Payload missing, building ...")
        from blc_portable.payload.builder import build_payload

        build_payload()
        print("[build_exe] Payload built successfully")
    manifest = json.loads(MANIFEST_PATH.read_bytes())
    errors = validate_manifest(manifest, payload)
    if errors:
        raise RuntimeError("无法使用当前 Payload，" + "，".join(errors[:5]))
    return manifest


def check_engine_pack_info() -> None:
    """验证 Engine Pack 信息文件存在且 CRC32/SHA-256 非空。

    校验链:
    - CRC32 (8 hex) / SHA-256 (64 hex) / size_bytes / filename
    - engine_pack_version 匹配
    - artifact_class 必须显式存在 — 缺失或为 fixture → 失败
    - format_version == 当前 Engine Pack Schema
    - content_manifest_sha256 / model_lock_sha256 非空且 64 hex
    - expected_engine_ids 与锁定的模型目录一致
    - engine_pack_api_version / model_set_version 存在
    - size_bytes >= 500 MB (排除 fixture)

    设置环境变量 BLC_FIXTURE_BUILD=1 可跳过所有校验 (仅 PR/CI 快速测试用途)。
    正式 Release 禁止使用任何 bypass 环境变量。

    :raises RuntimeError: Engine Pack 信息不完整 (非 Fixture 模式)。
    """
    import json
    import os

    is_fixture = os.environ.get("BLC_FIXTURE_BUILD") == "1"

    if is_fixture:
        print("  [FIXTURE] BLC_FIXTURE_BUILD=1, skip Engine Pack info validation")
        return

    ENGINE_PACK_INFO_PATH = PORTABLE_DIR / "resources" / "engine_pack_info.json"

    if not ENGINE_PACK_INFO_PATH.exists():
        raise RuntimeError(
            "engine_pack_info.json missing: " + str(ENGINE_PACK_INFO_PATH) + "\n"
            "Run: python build_engine_pack.py --from-cache"
        )

    try:
        metadata = ExternalMetadata.from_dict(json.loads(ENGINE_PACK_INFO_PATH.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        raise RuntimeError(f"Engine Pack metadata schema invalid: {exc}") from exc

    errors = metadata.validate()
    if metadata.engine_pack_version != RELEASE_VERSION:
        errors.append(f"Engine Pack version mismatch: {metadata.engine_pack_version} != {RELEASE_VERSION}")
    if metadata.artifact_class != "production":
        errors.append(f"artifact_class is {metadata.artifact_class!r} — production build requires 'production'")
    if metadata.model_lock_sha256:
        model_lock_path = PORTABLE_DIR / "config" / "model_sources.lock.json"
        if not model_lock_path.is_file():
            errors.append(f"model lock missing: {model_lock_path}")
        else:
            expected_model_lock_sha = compute_model_lock_sha256(model_lock_path)
            if metadata.model_lock_sha256 != expected_model_lock_sha:
                errors.append(
                    "model_lock_sha256 mismatch: "
                    f"metadata={metadata.model_lock_sha256} current={expected_model_lock_sha}"
                )
    if metadata.size_bytes < 500_000_000:
        errors.append(f"size_bytes too small for production ({metadata.size_bytes} < 500 MB) — likely a fixture")

    if errors:
        error_msg = "Engine Pack validation FAILED:\n  - " + "\n  - ".join(errors)
        raise RuntimeError(error_msg)

    print(
        f"  Engine Pack OK: CRC32={metadata.crc32} SHA256={metadata.sha256[:16]}... "
        f"API={metadata.engine_pack_api_version} Models={metadata.model_set_version} "
        f"Size={metadata.size_bytes / (1024**3):.1f} GB"
    )


def _generate_default_engine_pack_info() -> dict:
    """生成默认 Engine Pack 信息占位（仅供 Engine Pack 构建本身使用）。

    注意: 此函数的目的是辅助 Engine Pack 构建流程生成初始占位文件。
    Lite/Final 构建不应调用此函数，必须有真实的 Engine Pack 信息。

    :returns: 默认占位字典。
    """
    from blc_portable.engine_pack.manifest import get_all_engine_ids

    return {
        "format_version": ENGINE_PACK_SCHEMA_VERSION,
        "artifact_class": "fixture",
        "engine_pack_version": RELEASE_VERSION,
        "portable_release_version": RELEASE_VERSION,
        "engine_pack_api_version": ENGINE_PACK_SCHEMA_VERSION,
        "model_set_version": 5,
        "filename": f"BiliLiveCut-EnginePack-{RELEASE_VERSION}.zip",
        "size_bytes": 0,
        "crc32": "",
        "sha256": "",
        "content_manifest_sha256": "",
        "model_lock_sha256": "",
        "source_commit": "",
        "builder_commit": "",
        "build_timestamp": "",
        "expected_engine_ids": get_all_engine_ids(),
    }


def build_exe(*, without_engine_pack: bool = False) -> Path:
    """Build Portable Lite EXE.

    :param without_engine_pack: Build without embedded Engine Pack metadata.
    :returns: Path to generated EXE.
    """
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print(f"  BiliLiveCut Portable Lite {RELEASE_VERSION}")
    print("=" * 60)

    license_sha256 = project_license_sha256()
    bootstrap_wheels = check_bootstrap_wheels()

    # Build Payload
    manifest = build_payload_if_needed()

    # Official GitHub releases do not distribute the multi-gigabyte Engine Pack.
    if without_engine_pack:
        print("  Engine Pack metadata: omitted (user-supplied pack or online model download)")
    else:
        check_engine_pack_info()

    print(f"  Payload SHA256: {str(manifest['payload_sha256'])[:32]}")
    print(f"  Source: {manifest['core_source_commit_short']}")

    # Read Engine Pack info
    if not without_engine_pack and ENGINE_PACK_INFO_PATH.exists():
        ep_info = json.loads(ENGINE_PACK_INFO_PATH.read_text(encoding="utf-8"))
        print(f"  Engine Pack: {ep_info.get('filename', 'N/A')} CRC32={ep_info.get('crc32', 'N/A')}")

    # PyInstaller build
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(PORTABLE_DIR / "build" / "pyinstaller"),
        str(SPEC_FILE),
    ]

    print("\n  PyInstaller compiling ...")
    build_env = os.environ.copy()
    if without_engine_pack:
        build_env["BLC_OMIT_ENGINE_PACK_INFO"] = "1"
    else:
        build_env.pop("BLC_OMIT_ENGINE_PACK_INFO", None)
    result = subprocess.run(cmd, cwd=str(PORTABLE_DIR), env=build_env)

    if result.returncode != 0:
        print(f"\n[Error] PyInstaller failed (exit code {result.returncode})")
        sys.exit(1)

    exe_path = DIST_DIR / f"BiliLiveCut-Portable-Lite-v{RELEASE_VERSION}-x64.exe"
    if not exe_path.exists():
        print(f"\n[Error] EXE not found: {exe_path}")
        sys.exit(1)

    _verify_frozen_contents(exe_path, bootstrap_wheels)

    # 生成 build-manifest.json
    is_fixture = os.environ.get("BLC_FIXTURE_BUILD") == "1"
    build_manifest = {
        "release_version": RELEASE_VERSION,
        "source_commit": manifest["core_source_commit"],
        "source_commit_short": manifest["core_source_commit_short"],
        "builder_commit": manifest["builder_commit"],
        "architecture": "x64",
        "artifact_type": "lite",
        "payload_sha256": manifest["payload_sha256"],
        "artifact_sha256": "",
        "ci_build": is_fixture,
        "engine_pack_metadata": "omitted" if without_engine_pack else "embedded",
        "bootstrap_wheels": bootstrap_wheels,
        "runtime_locks": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(BOOTSTRAP_WHEELS_CONFIG.parent.glob("requirements-runtime-*-win-x64.lock"))
        },
        "project_license": PROJECT_LICENSE_ID,
        "project_license_sha256": license_sha256,
    }

    # 如果 Engine Pack 信息存在，添加 CRC32
    if not without_engine_pack and ENGINE_PACK_INFO_PATH.exists():
        ep_info = json.loads(ENGINE_PACK_INFO_PATH.read_text(encoding="utf-8"))
        build_manifest["engine_pack_crc32"] = ep_info.get("crc32", "")

    hasher = hashlib.sha256()
    crc_val: int = 0
    with open(exe_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
            crc_val = zlib.crc32(chunk, crc_val)
    build_manifest["artifact_sha256"] = hasher.hexdigest()
    build_manifest["artifact_crc32"] = f"{crc_val & 0xFFFFFFFF:08X}"

    bm_path = DIST_DIR / "build-manifest.json"
    bm_path.write_text(json.dumps(build_manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # SHA256SUMS + CRC32SUMS
    sums_path = DIST_DIR / "SHA256SUMS.txt"
    sums_path.write_text(f"{build_manifest['artifact_sha256']}  {exe_path.name}\n", encoding="utf-8")
    crc_path = DIST_DIR / "CRC32SUMS.txt"
    crc_path.write_text(f"{build_manifest['artifact_crc32']}  {exe_path.name}\n", encoding="utf-8")

    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"\n  [OK] {exe_path.name} ({size_mb:.1f} MB)")
    print(f"  SHA256: {build_manifest['artifact_sha256'][:32]}")
    print(f"  CRC32: {build_manifest['artifact_crc32']}")
    if "engine_pack_crc32" in build_manifest:
        print(f"  Embedded Engine Pack CRC32: {build_manifest['engine_pack_crc32']}")

    return exe_path


def main(argv: list[str] | None = None) -> int:
    """入口 — 供薄入口调用。

    :returns: 0 成功, 1 失败。
    """
    configure_console_encoding()
    parser = argparse.ArgumentParser(description="Build the BiliLiveCut Portable Lite executable")
    parser.add_argument(
        "--without-engine-pack",
        action="store_true",
        help="omit Engine Pack metadata (official GitHub Release mode)",
    )
    args = parser.parse_args(argv)

    try:
        build_exe(without_engine_pack=args.without_engine_pack)
        return 0
    except SystemExit as e:
        return int(str(e)) if str(e) else 0
    except Exception as exc:
        # Windows GBK/cp1252 encoding may fail on Chinese error messages
        try:
            print(f"[Error] {exc}")
        except UnicodeEncodeError:
            print(f"[Error] {exc!r}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
