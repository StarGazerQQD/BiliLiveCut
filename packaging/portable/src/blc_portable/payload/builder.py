"""Payload 构建器 — 构建 source_payload.zip 和完整 Manifest。

流程:
1. 从发布标签对应的 Git 提交提取源码 → staging/
2. 注入同一提交的发布身份
3. 构建 ZIP (收集 included_files 集合)
4. 基于 included_files 生成 Manifest (文件数/Hash 与 ZIP 严格一致)
5. 逐文件交叉校验 ZIP vs Manifest
6. 可复现性验证 (重新构建, 相同 SHA-256)
"""

from __future__ import annotations

import importlib.util
import json
import logging
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from pathlib import Path

from blc_portable.console import configure_console_encoding

from .manifest import (
    RELEASE_VERSION,
    SOURCE_COMMIT_FULL,
    SOURCE_COMMIT_SHORT,
    create_manifest,
    validate_manifest,
)
from .source_snapshot import (
    extract_source,
    verify_source_origin,
    verify_workspace_source_baseline,
)

_logger = logging.getLogger(__name__)

# 输出目录
PORTABLE_ROOT = Path(__file__).resolve().parent.parent.parent.parent
BUILD_DIR = PORTABLE_ROOT / "build"
DIST_DIR = PORTABLE_ROOT / "dist"
PAYLOAD_DIR = DIST_DIR / "payload"

# Payload lists — single source from file_plan.py
from .file_plan import (  # noqa: E402, I001
    EXCLUDE_PATTERNS as PAYLOAD_EXCLUDE,
    PAYLOAD_ITEMS as PAYLOAD_INCLUDE,
)

PAYLOAD_INCLUDE = list(PAYLOAD_INCLUDE)
PAYLOAD_EXCLUDE = list(PAYLOAD_EXCLUDE)

# 目标平台 (Portable 始终为 Windows x64)
TARGET_PLATFORM = "win_x64"


def _should_include(rel_path: str) -> bool:
    """判断路径是否应进入 Payload。

    :param rel_path: 相对于 staging 根的路径 (POSIX)。
    :returns: True 表示包含。
    """
    if rel_path.startswith("frontend/"):
        return rel_path.startswith("frontend/dist/")

    for pattern in PAYLOAD_EXCLUDE:
        if pattern.endswith("/"):
            if rel_path == pattern.rstrip("/") or rel_path.startswith(pattern):
                return False
        elif pattern.startswith("*"):
            if rel_path.endswith(pattern[1:]):
                return False
        elif rel_path == pattern:
            return False

    for pattern in PAYLOAD_INCLUDE:
        if pattern.endswith("/"):
            if rel_path == pattern.rstrip("/") or rel_path.startswith(pattern):
                return True
        elif rel_path == pattern:
            return True

    return False


def _collect_included_files(staging_dir: Path) -> list[str]:
    """收集所有应进入 Payload 的文件 (排序后返回相对路径)。

    :param staging_dir: staging 目录。
    :returns: 排序后的文件路径列表。
    """
    files: list[str] = []
    for p in sorted(staging_dir.rglob("*")):
        if p.is_file():
            rel = p.relative_to(staging_dir).as_posix()
            if _should_include(rel):
                files.append(rel)
    return files


def _write_zip(
    zip_path: Path,
    staging_dir: Path,
    included_files: list[str],
) -> None:
    """将 included_files 写入 ZIP，使用固定时间戳确保可复现。

    :param zip_path: 目标 ZIP 路径。
    :param staging_dir: staging 目录。
    :param included_files: 要写入的文件路径列表。
    """
    with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in included_files:
            fp = staging_dir / rel
            info = zipfile.ZipInfo(rel, (2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, fp.read_bytes())

    _logger.info(
        "ZIP: %s (%d bytes, %d files)",
        zip_path.name,
        zip_path.stat().st_size,
        len(included_files),
    )


def _safe_extract_zip(zip_path: Path, dest: Path) -> list[str]:
    """安全解压 ZIP，防止 Zip Slip、绝对路径、符号链接。

    :param zip_path: ZIP 文件路径。
    :param dest: 目标目录。
    :returns: 解压的文件列表。
    :raises RuntimeError: 检测到不安全路径时。
    """
    extracted: list[str] = []
    dest = dest.resolve()

    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.namelist():
            if member.startswith("/"):
                raise RuntimeError(f"ZIP 包含绝对路径: {member}")
            if ".." in member.split("/"):
                raise RuntimeError(f"ZIP 包含路径遍历: {member}")
            if ":" in member:
                raise RuntimeError(f"ZIP 包含盘符: {member}")

            target = (dest / member).resolve()
            if not str(target).startswith(str(dest)):
                raise RuntimeError(f"ZIP 路径越界: {member} -> {target}")

            if member.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(member))
                extracted.append(member)

    return extracted


# ── 原生加速模块编译与注入 ─────────────────────────────────


def _windows_extension_suffix() -> str:
    """返回当前解释器的 Windows 扩展后缀，非 Windows 构建环境直接失败。"""
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    if not isinstance(suffix, str) or not suffix.endswith(".pyd"):
        raise RuntimeError(f"无法为 {TARGET_PLATFORM} 生成扩展：当前 EXT_SUFFIX={suffix!r}")
    return suffix


def _expected_windows_native_modules(accelerator_dir: Path) -> dict[str, Path]:
    """返回当前 Python ABI 对应的 Windows 原生模块路径。"""
    suffix = _windows_extension_suffix()
    return {
        "c": accelerator_dir / f"_c_speedups{suffix}",
        "cython": accelerator_dir / f"_cython_speedups{suffix}",
        "repeat": accelerator_dir / f"_repeat_speedups{suffix}",
        "rust": accelerator_dir / f"_rust_speedups{suffix}",
    }


def _compile_and_copy_native_modules(staging_dir: Path) -> dict[str, bool]:
    """只从已冻结的源码编译，隔离编译副产物和开发目录。"""
    if TARGET_PLATFORM != "win_x64":
        raise RuntimeError(f"不支持的 Payload 目标平台：{TARGET_PLATFORM}")
    if sys.platform != "win32":
        raise RuntimeError(f"{TARGET_PLATFORM} Payload 必须在 Windows 构建，当前平台为 {sys.platform}")

    with tempfile.TemporaryDirectory(prefix="blc-native-") as temporary:
        root = Path(temporary)
        for file in ("setup.py", "setup_c.py", "pyproject.toml", "README.md"):
            shutil.copy2(staging_dir / file, root / file)
        for directory in ("app", "tools/native"):
            shutil.copytree(staging_dir / directory, root / directory)
        return _build_snapshot_extensions(root, staging_dir / "app" / "accelerators")


def _build_snapshot_extensions(repo_root: Path, staging_accelerators: Path) -> dict[str, bool]:
    """编译并检测快照的本机路径和 ABI，仅复制本轮生成的模块。"""
    import subprocess as _sp

    results = {"c": False, "cython": False, "repeat": False, "rust": False}
    expected = _expected_windows_native_modules(repo_root / "app" / "accelerators")
    # 构建返回零仍须生成新文件；旧产物不能冒充本次成功。
    for artifact in expected.values():
        artifact.unlink(missing_ok=True)

    def _run_build(name: str, command: list[str], timeout: int) -> bool:
        """运行单个原生构建，并以目标文件实际存在作为成功条件。"""
        try:
            completed = _sp.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(repo_root),
                timeout=timeout,
            )
        except (OSError, _sp.SubprocessError) as exc:
            _logger.warning("%s extension compilation exception: %s", name, exc)
            return False

        if completed.returncode != 0:
            diagnostic = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part.strip())
            _logger.warning(
                "%s extension compilation failed (exit=%d): %s",
                name,
                completed.returncode,
                diagnostic[-2000:],
            )
            return False
        if not expected[name].is_file():
            _logger.warning(
                "%s extension command succeeded but expected artifact is missing: %s",
                name,
                expected[name],
            )
            return False

        _logger.info("%s extension compiled: %s", name, expected[name].name)
        return True

    # ── C 扩展 ──
    _logger.info("Compiling C extension...")
    results["c"] = _run_build(
        "c",
        [sys.executable, str(repo_root / "setup_c.py"), "build_ext", "--inplace", "--force"],
        120,
    )

    # ── Cython 扩展 ──
    if importlib.util.find_spec("Cython") is None:
        _logger.warning("Cython extension compilation skipped: Cython is not installed")
    else:
        _logger.info("Compiling Cython extension...")
        results["cython"] = _run_build(
            "cython",
            [sys.executable, str(repo_root / "setup.py"), "build_ext", "--inplace", "--force"],
            300,
        )

        results["repeat"] = results["cython"] and expected["repeat"].is_file()
        if not results["repeat"]:
            _logger.warning("C++ repeat extension is missing after Cython build: %s", expected["repeat"])

    # ── Rust 扩展 ──
    _logger.info("Compiling Rust extension...")
    results["rust"] = _run_build(
        "rust",
        [sys.executable, str(repo_root / "tools" / "native" / "build_rust.py")],
        300,
    )

    missing_required = [name for name in ("c", "cython", "repeat", "rust") if not results[name]]
    if missing_required:
        raise RuntimeError(f"Windows Payload 缺少必需原生模块：{', '.join(missing_required)}")

    # 只复制当前 ABI 的已验证 Windows 产物；禁止混入旧 ABI 或其他平台文件。
    private_roots = {str(path.resolve()) for path in (repo_root, PORTABLE_ROOT.parent.parent, Path.home())}
    private_roots.update(prefix.replace("\\", "/") for prefix in tuple(private_roots))
    for name, source in expected.items():
        if not results[name]:
            continue
        contents = source.read_bytes()
        if any(prefix.encode(encoding) in contents for prefix in private_roots for encoding in ("utf-8", "utf-16-le")):
            raise RuntimeError(f"原生模块包含本机构建路径：{source.name}")
        destination = staging_accelerators / source.name
        shutil.copy2(source, destination)
        _logger.info("Copied native module: %s (%d bytes)", source.name, destination.stat().st_size)

    licenses = staging_accelerators / "licenses"
    licenses.mkdir(parents=True, exist_ok=True)
    shutil.copy2(repo_root / "tools/native/repeat/vendor/libsais/LICENSE", licenses / "libsais-LICENSE.txt")
    return results


# ── 主构建流程 ────────────────────────────────────────


def _build_frontend(staging_dir: Path) -> None:
    """只从已冻结的源码快照构建前端，运行时无需 Node.js。"""
    frontend = staging_dir / "frontend"
    if not (frontend / "package-lock.json").is_file():
        raise RuntimeError("Portable 源码基线不包含 React 前端，请在提交源码后同步发布基线")
    npm = shutil.which("npm")
    if npm is None:
        raise RuntimeError("构建前端需要 Node.js 24 与 npm（运行 Portable 不需要）")
    subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=frontend, check=True, timeout=300)
    subprocess.run([npm, "run", "build"], cwd=frontend, check=True, timeout=180)
    if not (frontend / "dist" / "index.html").is_file():
        raise RuntimeError("前端构建未生成 index.html")


def build_payload(
    builder_commit: str | None = None,
    skip_reproducible: bool = False,
) -> dict:
    """构建完整 Payload: 提取 → 身份校验 → ZIP → Manifest → 校验。

    所有文件级操作基于唯一的 included_files 集合。

    :param builder_commit: 构建工具 Commit (默认当前 HEAD)。
    :param skip_reproducible: 跳过可复现性验证。
    :returns: 构建报告 dict。
    """
    if builder_commit is not None and builder_commit != SOURCE_COMMIT_FULL:
        raise ValueError("The builder and payload must use the same commit")
    builder_commit = SOURCE_COMMIT_FULL

    verify_workspace_source_baseline(SOURCE_COMMIT_FULL)

    # 清理并创建输出目录
    staging_dir = BUILD_DIR / "payload_staging"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    PAYLOAD_DIR.mkdir(parents=True, exist_ok=True)

    # Step 1: 提取源码
    _logger.info("Step 1: Extracting source from %s", SOURCE_COMMIT_SHORT)
    extract_report = extract_source(SOURCE_COMMIT_FULL, staging_dir)

    _logger.info("Step 2: Verifying source origin")
    verify_source_origin(staging_dir, SOURCE_COMMIT_FULL)

    from version_loader import stamp_distribution

    stamp_distribution(staging_dir)
    _logger.info("Step 3: Compiling native extensions...")
    native_results = _compile_and_copy_native_modules(staging_dir)
    _logger.info("Native module results: %s", native_results)
    _build_frontend(staging_dir)

    # Step 4: 收集统一文件集合
    _logger.info("Step 4: Collecting included files")
    included_files = _collect_included_files(staging_dir)
    _logger.info("Included files: %d", len(included_files))

    # Step 5: 构建 ZIP
    _logger.info("Step 5: Building source_payload.zip")
    zip_path = PAYLOAD_DIR / "source_payload.zip"
    _write_zip(zip_path, staging_dir, included_files)

    # Step 6: 生成 Manifest (基于 included_files)
    _logger.info("Step 6: Generating Manifest")
    manifest = create_manifest(
        payload_zip_path=zip_path,
        staging_dir=staging_dir,
        included_file_relpaths=included_files,
        source_commit_full=SOURCE_COMMIT_FULL,
        builder_commit_full=builder_commit,
        target_platform=TARGET_PLATFORM,
    )

    manifest_path = PAYLOAD_DIR / "payload_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # Step 7: 交叉校验 Manifest vs ZIP
    _logger.info("Step 7: Cross-validating Manifest vs ZIP")
    errors = validate_manifest(manifest, zip_path, staging_dir=staging_dir)
    if errors:
        for err in errors:
            _logger.error("Validation failed: %s", err)
        raise RuntimeError(f"Payload validation failed: {len(errors)} errors")

    # Step 8: 生成 SHA256SUMS
    _logger.info("Step 8: Generating SHA256SUMS")
    from .manifest import compute_file_sha256

    sums_lines: list[str] = []
    for p in sorted(PAYLOAD_DIR.glob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            sha = compute_file_sha256(p)
            sums_lines.append(f"{sha}  {p.name}")

    sums_path = PAYLOAD_DIR / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    # Step 9: 可复现性验证
    _logger.info("Step 9: Reproducibility verification")
    if skip_reproducible:
        _logger.warning("Reproducibility verification skipped (--skip-reproducible)")
        from .manifest import compute_payload_sha256

        hash1 = compute_payload_sha256(zip_path)
        verified = False
    else:
        verify_staging = BUILD_DIR / "payload_staging_verify"
        if verify_staging.exists():
            shutil.rmtree(verify_staging)
        verify_staging.mkdir(parents=True, exist_ok=True)

        verify_zip = BUILD_DIR / "verify_payload.zip"

        # 完全相同的构建流程
        extract_source(SOURCE_COMMIT_FULL, verify_staging)
        verify_source_origin(verify_staging, SOURCE_COMMIT_FULL)
        stamp_distribution(verify_staging)
        _compile_and_copy_native_modules(verify_staging)
        _build_frontend(verify_staging)

        # 使用同一套 included_files 逻辑收集文件
        v_included = _collect_included_files(verify_staging)
        _write_zip(verify_zip, verify_staging, v_included)

        from .manifest import compute_payload_sha256

        hash1 = compute_payload_sha256(zip_path)
        hash2 = compute_payload_sha256(verify_zip)

        if hash1 != hash2:
            shutil.rmtree(verify_staging)
            verify_zip.unlink()
            raise RuntimeError(f"Reproducibility failed: hash1={hash1[:16]} hash2={hash2[:16]}")

        shutil.rmtree(verify_staging)
        verify_zip.unlink()
        verified = True

    # 报告
    report = {
        "release_version": RELEASE_VERSION,
        "source_commit_short": SOURCE_COMMIT_SHORT,
        "source_commit_full": SOURCE_COMMIT_FULL,
        "builder_commit_full": builder_commit,
        "source_file_count": extract_report["file_count"],
        "payload_file_count": len(included_files),
        "payload_sha256": hash1,
        "verified_reproducible": verified,
        "target_platform": TARGET_PLATFORM,
        "zip_path": str(zip_path.resolve()),
        "manifest_path": str(manifest_path.resolve()),
        "output_dir": str(PAYLOAD_DIR.resolve()),
    }

    _logger.info("Payload build complete: %s", json.dumps(report, indent=2))
    return report


def _run_build_payload_main() -> None:
    """CLI entry point."""
    configure_console_encoding()
    logging.basicConfig(level=logging.INFO, format="[%(name)s] %(message)s")

    try:
        report = build_payload()
        print("\nBuild successful:")
        print(f"  Payload: {report['zip_path']}")
        print(f"  Manifest: {report['manifest_path']}")
        print(f"  Files: {report['payload_file_count']}")
        print(f"  SHA256: {report['payload_sha256'][:32]}")
        print(f"  Reproducible: {report['verified_reproducible']}")
    except Exception as exc:
        print(f"\nBuild failed: {exc}")
        sys.exit(1)


def main() -> int:
    """Entry point for thin wrapper.

    :returns: 0 success, 1 failure.
    """
    configure_console_encoding()

    import argparse as _argparse

    parser = _argparse.ArgumentParser(description="Build Payload")
    parser.add_argument("--skip-reproducible", action="store_true", help="Skip reproducibility verification")
    args = parser.parse_args()

    try:
        build_payload(skip_reproducible=args.skip_reproducible)
        return 0
    except SystemExit as e:
        return int(str(e)) if str(e) else 0
    except Exception as exc:
        print(f"[Error] {exc}")
        return 1


if __name__ == "__main__":
    _run_build_payload_main()
