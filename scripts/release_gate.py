#!/usr/bin/env python3
"""Unified release gate — 本地可调用的发布门禁命令。

按顺序执行 Release 发布前的全部检查:
  1. release_audit (完整审计)
  2. version_consistency (版本一致性)
  3. 便携版、Docker、前端和文档依赖审计
  4. 源码包清单与共用 pre-commit 质量检查
  5. Payload 构建 + Manifest/ZIP 契约验证
  6. Portable production provisioning 编排测试
  7. 主线全部测试
  8. Portable 全部测试

任一步骤失败都会关闭门禁并最终返回非零退出码 (fail-closed)。

用法:
    python scripts/release_gate.py
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WHEEL_TEST = "tests/integration/test_wheel_frontend.py"

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
RESET = "\033[0m"


def _run(cmd: list[str], cwd: str | None = None, desc: str = "", env: dict[str, str] | None = None) -> bool:
    """Run a command and report success/failure.

    :param cmd: Command and args.
    :param cwd: Working directory.
    :param desc: Human-readable description.
    :param env: Optional child-process environment.
    :returns: True if command succeeded.
    """
    print(f"\n{YELLOW}[{desc}]{RESET}")
    print(f"  $ {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=cwd or str(REPO_ROOT), env=env)
    if result.returncode == 0:
        print(f"{GREEN}  PASS{RESET}")
        return True
    else:
        print(f"{RED}  FAIL (exit={result.returncode}){RESET}")
        return False


def _pytest(path: str, desc: str = "", *, extra_args: tuple[str, ...] = ()) -> bool:
    """Run pytest on a path."""
    suite_name = "portable" if path.startswith("packaging/portable") else "main"
    temp_root = REPO_ROOT / "packaging" / "portable" / "build" / "release-gate-local"
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{suite_name}-", dir=temp_root, ignore_cleanup_errors=True) as run_dir:
        run_root = Path(run_dir)
        return _run(
            [
                sys.executable,
                "-m",
                "pytest",
                path,
                "-q",
                "--timeout=900" if path == WHEEL_TEST else "--timeout=120",
                "--fail-on-skip",
                f"--basetemp={run_root / 'pytest'}",
                "-o",
                f"cache_dir={run_root / 'cache'}",
                *extra_args,
            ],
            desc=desc or f"pytest {path}",
            env={**os.environ, "ASR_NO_MODEL_DOWNLOAD": "1"},
        )


def _verify_payload_checksums(payload_dir: Path) -> None:
    """只核对规定的两个产物，拒绝缺项、重复及非预期路径。"""
    required = {"source_payload.zip", "payload_manifest.json"}
    for line in (payload_dir / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        expected, filename = line.split(maxsplit=1)
        if filename not in required:
            raise ValueError(f"重复或非预期的载荷摘要项：{filename}")
        required.remove(filename)
        path = payload_dir / filename
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"无效载荷文件：{filename}")
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected.lower():
            raise ValueError(f"载荷摘要不一致：{filename}")
    if required:
        raise ValueError(f"缺少载荷摘要：{', '.join(sorted(required))}")


def main() -> int:  # noqa: D103
    print("=" * 60)
    print("  BiliLiveCut Release Gate")
    print("=" * 60)

    all_ok = True

    # ── Step 1: release_audit ──
    all_ok &= _run([sys.executable, "scripts/release_audit.py"], desc="1/9 release_audit")

    # ── Step 2: version_consistency ──
    all_ok &= _run([sys.executable, "scripts/check_version_consistency.py"], desc="2/9 version_consistency")

    # 前端和文档的构建工具也属于发布依赖。
    all_ok &= _run(
        [sys.executable, "scripts/audit_portable_runtime_locks.py"],
        desc="3/9 Portable and Docker runtime lock audit",
    )
    npm = shutil.which("npm")
    if npm is None:
        print(f"{RED}  缺少 npm，无法审计前端和文档依赖{RESET}")
        return 1
    for project in ("frontend", "docs"):
        all_ok &= _run(
            [npm, "--prefix", project, "audit", "--include=dev", "--audit-level=low"],
            desc=f"3/9 {project} npm audit",
        )

    # ── Step 4: 与提交及 CI 共用轻量质量检查 ──
    all_ok &= _run(
        [
            sys.executable,
            "-m",
            "check_manifest",
            "--no-build-isolation",
            "--ignore",
            ".cursor/*,.cursor/rules/*,.dockerignore",
        ],
        desc="4/9 source manifest",
    )
    all_ok &= _run(
        [sys.executable, "-m", "pre_commit", "run", "--all-files", "--show-diff-on-failure"],
        desc="4/9 pre-commit quality checks",
    )

    # ── Step 5: Payload 构建 + 契约验证 ──
    payload_built = _run([sys.executable, "packaging/portable/build_payload.py"], desc="5/9 build_payload")
    all_ok &= payload_built

    # Payload contract cross-verify
    payload_ok = True
    try:
        if not payload_built:
            raise RuntimeError("Payload 构建失败；拒绝校验已有产物")

        import json
        import zipfile

        payload_dir = REPO_ROOT / "packaging/portable/dist/payload"
        m = json.loads((payload_dir / "payload_manifest.json").read_text("utf-8"))
        with zipfile.ZipFile(payload_dir / "source_payload.zip") as zf:
            entries = set(zf.namelist())
            zf_cnt = sum(1 for name in entries if not name.endswith("/"))
        mf_cnt = m["file_count"]
        mf_entries = len(m["files"])
        if zf_cnt != mf_cnt or zf_cnt != mf_entries:
            print(f"{RED}  5/9 Payload contract FAIL: ZIP={zf_cnt} MF={mf_cnt} files={mf_entries}{RESET}")
            payload_ok = False

        required_native = {
            "app/accelerators/_rust_speedups.abi3.pyd",
            "app/accelerators/licenses/libsais-LICENSE.txt",
        }
        missing_native = sorted(required_native - entries)
        if missing_native:
            print(f"{RED}  5/9 Payload native contract FAIL: missing={missing_native}{RESET}")
            payload_ok = False
        foreign_native = sorted(
            name for name in entries - required_native if name.lower().endswith((".pyd", ".so", ".dll"))
        )
        if foreign_native:
            print(f"{RED}  5/9 Payload native contract FAIL: foreign={foreign_native}{RESET}")
            payload_ok = False

        _verify_payload_checksums(payload_dir)
        if payload_ok:
            print(f"{GREEN}  5/9 Payload contract OK: {zf_cnt} files{RESET}")
    except Exception as exc:
        print(f"{RED}  5/9 Payload contract FAIL: {exc}{RESET}")
        payload_ok = False
    all_ok &= payload_ok

    # ── Step 6: production provisioning 编排 ──
    all_ok &= _pytest(
        "packaging/portable/tests/test_provisioning_orchestration.py",
        desc="6/9 production provisioning orchestration",
    )

    # ── Step 7: 主线测试 ──
    all_ok &= _pytest(WHEEL_TEST, desc="7/9 installed wheel tests")
    all_ok &= _pytest("tests/", desc="7/9 main tests", extra_args=(f"--ignore={WHEEL_TEST}",))

    # ── Step 8: Portable 测试 ──
    all_ok &= _pytest("packaging/portable/tests/", desc="8/9 portable tests")

    # ── Step 9: 最终判断 ──
    print(f"\n{'=' * 60}")
    if all_ok:
        print(f"{GREEN}  ALL CHECKS PASSED — ready to release{RESET}")
    else:
        print(f"{RED}  SOME CHECKS FAILED — cannot release{RESET}")
    print(f"{'=' * 60}")

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
