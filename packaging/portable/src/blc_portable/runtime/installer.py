"""Runtime 安装器 — 从 Payload ZIP 原子安装源码到 releases/ 目录。

使用内容寻址 Release ID + 安装锁 + staging + atomic rename + rollback。
"""

from __future__ import annotations

import hashlib
import json
import uuid
import zipfile
from pathlib import Path
from typing import Any

from blc_portable.atomic_fs import replace_with_retry, rmtree_with_retry


def compute_payload_hash(zip_path: Path) -> str:
    """流式计算 Payload ZIP 的 SHA-256。

    :param zip_path: ZIP 路径。
    :returns: SHA-256 十六进制。
    """
    hasher = hashlib.sha256()
    with open(zip_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def build_release_id(version: str, commit_short: str, payload_hash: str) -> str:
    """构建内容寻址 Release ID。

    :param version: 版本号。
    :param commit_short: 短 Commit hash。
    :param payload_hash: Payload SHA-256 的前 12 位。
    :returns: Release ID 字符串。
    """
    return f"{version}+{commit_short}+{payload_hash[:12]}"


def install_from_payload(
    app_root: Path,
    zip_path: Path,
    manifest: dict[str, Any],
    expected_hash: str,
    expected_version: str,
    expected_commit: str,
) -> Path:
    """从 Payload ZIP 原子安装源码到 releases 目录。

    校验链: Payload SHA → Manifest version/commit → file_count → 逐文件 cross-verify。

    :param app_root: 应用根目录。
    :param zip_path: Payload ZIP 路径。
    :param manifest: Payload manifest 字典。
    :param expected_hash: 期望 Payload SHA-256。
    :param expected_version: 期望版本。
    :param expected_commit: 期望短 Commit。
    :returns: 已安装的 Release 目录。
    :raises RuntimeError: 校验或安装失败时。
    """
    from blc_portable.payload.manifest import compute_file_sha256, validate_manifest

    manifest_errors = validate_manifest(manifest, zip_path)
    if manifest_errors:
        raise RuntimeError("Payload manifest validation failed: " + "; ".join(manifest_errors[:5]))

    # Level 1: Payload SHA-256
    actual_hash = compute_payload_hash(zip_path)
    if actual_hash != expected_hash:
        raise RuntimeError(f"Payload hash mismatch: actual={actual_hash[:16]} expected={expected_hash[:16]}")

    # Level 2: Version and commit
    if manifest.get("portable_release_version") != expected_version:
        raise RuntimeError(
            f"Payload version mismatch: {manifest.get('portable_release_version')} != {expected_version}"
        )
    if manifest.get("core_source_commit_short") != expected_commit:
        raise RuntimeError(f"Source commit mismatch: {manifest.get('core_source_commit_short')} != {expected_commit}")

    # Level 3: file_count must be present and non-zero
    file_count = manifest.get("file_count", 0)
    if not isinstance(file_count, int) or file_count < 1:
        raise RuntimeError(f"Manifest file_count invalid: {file_count}")

    print(
        f"  Payload: v{expected_version} | Source: {expected_commit} | SHA256: {actual_hash[:16]} | Files: {file_count}"
    )

    # 内容寻址 Release ID
    content_release_id = build_release_id(expected_version, expected_commit, actual_hash)

    from .__init__ import get_releases_dir, get_runtime_dir

    releases_dir = get_releases_dir(app_root)
    staging = get_runtime_dir(app_root) / f"staging-{uuid.uuid4().hex[:12]}"
    release_dir = releases_dir / content_release_id

    backup = releases_dir / f".backup-{uuid.uuid4().hex}"

    from blc_portable.archive.locks import FileLock, get_runtime_lock_path
    from blc_portable.archive.safe_zip import safe_extract

    lock = FileLock(get_runtime_lock_path(app_root))

    with lock.acquire(timeout=120):
        staging.mkdir(parents=True, exist_ok=False)
        target_replaced = False
        previous_saved = False
        activated = False
        try:
            # 安全解压
            actual_extracted: set[str] = set()
            with zipfile.ZipFile(zip_path) as zf:
                safe_extract(zf, staging)
                for name in zf.namelist():
                    if not name.endswith("/"):
                        actual_extracted.add(name)

            # Level 4: Key file existence
            for path in ["app/cli.py", "pyproject.toml"]:
                if not (staging / path).exists():
                    raise RuntimeError(f"Release missing key file: {path}")

            # Level 5: Cross-verify extracted files vs Manifest
            from blc_portable.payload.manifest import cross_verify_installed

            cross_errors = cross_verify_installed(staging, manifest)
            if cross_errors:
                error_detail = "; ".join(cross_errors[:5])
                raise RuntimeError(f"Installation cross-verify failed ({len(cross_errors)} errors): {error_detail}...")

            # Level 6: File count match
            if len(actual_extracted) != file_count:
                raise RuntimeError(
                    f"Extracted file count mismatch: extracted={len(actual_extracted)} manifest={file_count}"
                )

            installed_manifest_path = staging / "payload_manifest.json"
            installed_manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            manifest_sha256 = compute_file_sha256(installed_manifest_path)
            releases_dir.mkdir(parents=True, exist_ok=True)
            if release_dir.exists():
                replace_with_retry(release_dir, backup)
                previous_saved = True
            replace_with_retry(staging, release_dir)
            target_replaced = True

            # 写入 current.json
            from .activation import write_current_json

            write_current_json(
                app_root,
                release_id=content_release_id,
                release_version=expected_version,
                source_commit=manifest["core_source_commit"],
                source_commit_short=expected_commit,
                builder_commit=manifest["builder_commit"],
                payload_sha256=actual_hash,
                manifest_sha256=manifest_sha256,
            )
            activated = True
        finally:
            if not activated:
                if target_replaced:
                    replace_with_retry(release_dir, staging)
                if previous_saved:
                    replace_with_retry(backup, release_dir)
            elif previous_saved:
                rmtree_with_retry(backup)
            if not activated:
                rmtree_with_retry(staging)

    print(f"  Release installed: {release_dir}")
    return release_dir
