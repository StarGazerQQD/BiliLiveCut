"""Runtime verifier — Payload/Runtime integrity verification.

Provides both metadata checks (verify_runtime) and per-file content
verification (verify_runtime_files).
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from blc_portable.runtime.activation import read_current_json


def _streaming_sha256(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    """Streaming SHA-256 of a file."""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()


def verify_runtime(app_root: Path) -> tuple[bool, list[str]]:
    """验证已安装 Runtime 的完整性。

    检查: current.json、release 目录、Payload SHA、Manifest SHA、
    ABI、platform、architecture、source commit。

    :param app_root: 应用根目录。
    :returns: (通过, 错误列表)。
    """
    try:
        checked_release(app_root)
    except (ValueError, OSError) as exc:
        return False, [str(exc)]
    return True, []


def checked_release(app_root: Path) -> tuple[Path, dict[str, Any]]:
    """校验激活记录，并返回对应目录及同一次读取的清单。"""
    from blc_portable.payload.manifest import MANIFEST_FORMAT_VERSION, validate_manifest_schema

    from . import _find_embedded_manifest, get_releases_dir
    from .installer import build_release_id

    info = read_current_json(app_root)
    if info is None:
        raise ValueError("current.json 不符合当前发行版本、源码身份或 Runtime Schema")

    rid = info["release_id"]
    if rid != build_release_id(info["release_version"], info["source_commit_short"], info["payload_sha256"]):
        raise ValueError("current.json release_id 不匹配")
    release_dir = get_releases_dir(app_root) / rid
    if (
        release_dir.resolve().parent != get_releases_dir(app_root).resolve()
        or not (release_dir / "app/cli.py").is_file()
    ):
        raise ValueError("Release 目录无效或缺少 app/cli.py")
    expected = {
        "python_abi": f"cp{sys.version_info.major}{sys.version_info.minor}",
        "platform": sys.platform,
        "architecture": "x64" if sys.maxsize > 2**32 else "x86",
    }
    for field, value in expected.items():
        if info[field] != value:
            raise ValueError(f"Runtime {field} 不匹配: installed={info[field]} current={value}")

    raw = (release_dir / "payload_manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != info["manifest_sha256"]:
        raise ValueError("Runtime manifest_sha256 不匹配")
    manifest = json.loads(raw)
    schema_errors = validate_manifest_schema(manifest)
    if schema_errors or manifest["format_version"] != MANIFEST_FORMAT_VERSION:
        raise ValueError("; ".join(schema_errors) or "Payload manifest format_version 不匹配")
    for key, field in (
        ("portable_release_version", "release_version"),
        ("core_source_commit", "source_commit"),
        ("core_source_commit_short", "source_commit_short"),
        ("builder_commit", "builder_commit"),
        ("python_abi", "python_abi"),
        ("payload_sha256", "payload_sha256"),
    ):
        if manifest[key] != info[field]:
            raise ValueError(f"Runtime 清单 {key} 不匹配")
    if manifest["file_count"] != len(manifest["files"]) or "app/cli.py" not in manifest["files"]:
        raise ValueError("Runtime 清单文件数量不匹配或缺少 app/cli.py")
    # 仅冻结启动器有随程序分发的可信清单。源码目录的 dist 可能来自其他构建。
    if getattr(sys, "frozen", False):
        embedded = _find_embedded_manifest()
        if embedded is None or json.loads(embedded.read_bytes()) != manifest:
            raise ValueError("Runtime 嵌入清单缺失或不匹配")
    return release_dir, manifest


def verify_runtime_files(app_root: Path) -> tuple[bool, list[str]]:
    """Verify installed Runtime files against installed manifest.

    Checks: file existence, size, SHA-256 for every file in the release.
    Uses streaming SHA-256 (never read_bytes()) for large files.

    :param app_root: app root dir.
    :returns: (pass, error list).
    """
    errors: list[str] = []
    try:
        release_dir, manifest = checked_release(app_root)
    except (ValueError, OSError) as exc:
        return False, [str(exc)]

    file_count = 0
    size_mismatch = 0
    sha_mismatch = 0
    missing = 0
    extra_files = 0

    manifest_files = set()
    for fp_str, info in manifest["files"].items():
        manifest_files.add(fp_str)
        target = release_dir / fp_str
        if not target.is_file() or target.is_symlink() or not target.resolve().is_relative_to(release_dir.resolve()):
            missing += 1
            errors.append(f"Missing: {fp_str}")
            continue

        if not isinstance(info, dict) or set(info) != {"size", "sha256"}:
            errors.append(f"Invalid manifest file entry: {fp_str}")
            continue
        expected_size = info["size"]
        actual_size = target.stat().st_size
        if actual_size != expected_size:
            size_mismatch += 1

        expected_hash = info["sha256"]
        actual_hash = _streaming_sha256(target)
        if actual_hash != expected_hash:
            sha_mismatch += 1
        file_count += 1

    # Check for extra files not in manifest
    for actual_file in release_dir.rglob("*"):
        if actual_file.is_file():
            rel = actual_file.relative_to(release_dir).as_posix()
            if rel not in manifest_files and rel != "payload_manifest.json":
                extra_files += 1

    if missing:
        errors.append(f"Missing files: {missing}")
    if size_mismatch:
        errors.append(f"Size mismatches: {size_mismatch}")
    if sha_mismatch:
        errors.append(f"SHA-256 mismatches: {sha_mismatch}")
    if extra_files:
        errors.append(f"Extra files: {extra_files}")

    total_errors = missing + size_mismatch + sha_mismatch + extra_files
    return total_errors == 0 and len(errors) == 0, errors
