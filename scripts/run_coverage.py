#!/usr/bin/env python3
"""Unified CI coverage runner — 与 GitHub Actions 完全一致的覆盖率测量入口。

执行与 CI 相同的 pytest 命令, 解析 coverage.xml 输出精确数字,
诊断 Rust 扩展加载状态, 并提供差距分析。

用法:
    python scripts/run_coverage.py

输出示例:
    Statements:     11329
    Covered:         5502
    Missed:          5827
    Coverage:        48.57%
    Target 50%:      163 additional lines needed
    Target 51%:      276 additional lines needed
    Rust extension:  loaded (_rust_speedups.abi3.pyd)
    Result:          FAIL (48.57% < 50.00%)

退出码:
    0 = 覆盖率达标
    1 = 覆盖率不达标 (非零退出，与 CI 一致)

要求:
    - 使用项目运行环境，显式设置 BLC_SKIP_C_EXTENSIONS=1 时跳过原生诊断
    - 原生 CI（包括 macOS Clang）在调用前验证扩展；独立 Python 回退矩阵另行验收
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(REPO_ROOT))
COVERAGE_XML = REPO_ROOT / "coverage.xml"
PREFLIGHT_TESTS = {
    "Windows": ("tests/integration/test_frontend_console.py",),
    "Linux": ("tests/integration/test_state_events.py",),
    "macOS": (
        "tests/unit/test_process_tree.py",
        "tests/unit/test_process_control.py",
        "tests/unit/test_service_shutdown.py",
        "tests/integration/test_frontend_console.py",
    ),
}


def check_native_extension() -> tuple[bool, str]:
    """Check whether the runtime accepted the Rust extension.

    :returns: (loaded, description).
    """
    skip_flag = os.environ.get("BLC_SKIP_C_EXTENSIONS", "")
    if skip_flag.strip().lower() in ("1", "true", "yes"):
        return False, f"skipped (BLC_SKIP_C_EXTENSIONS={skip_flag})"

    from app.accelerators import dispatcher

    info = dispatcher.get_native_abi_info()
    if info["backend"] == "Rust":
        return True, f"loaded ({info['artifact_name']})"
    return False, "No compatible Rust extension loaded; coverage may differ from CI"


def parse_coverage_xml() -> dict | None:
    """Parse coverage.xml and extract exact numbers.

    Coverage.py XML root attributes:
      - lines-valid: total statements
      - lines-covered: covered statements
      - line-rate: coverage ratio (0.0-1.0)

    :returns: dict with {statements, covered, missed, percentage} or None if XML not found.
    """
    if not COVERAGE_XML.exists():
        return None

    try:
        tree = ET.parse(COVERAGE_XML)
        root = tree.getroot()

        statements = int(root.attrib.get("lines-valid", 0))
        covered = int(root.attrib.get("lines-covered", 0))
        missed = statements - covered

        if statements == 0:
            return None

        # line-rate is a decimal 0.0–1.0
        line_rate = float(root.attrib.get("line-rate", 0))
        pct = line_rate * 100

        return {
            "statements": statements,
            "covered": covered,
            "missed": missed,
            "percentage": pct,
        }
    except (ET.ParseError, ValueError, KeyError) as exc:
        print(f"WARNING: failed to parse coverage.xml: {exc}", file=sys.stderr)
        return None


def _preflight_options(platform: str) -> list[str]:
    """只复用当前平台必跑步骤留下的覆盖率，缺少任一段时拒绝排除用例。"""
    from coverage import CoverageData

    if platform not in PREFLIGHT_TESTS:
        raise ValueError(f"Unknown coverage preflight: {platform}")
    expected = {platform}
    paths = PREFLIGHT_TESTS[platform]
    if platform in {"Windows", "Linux"}:
        expected.add(f"unit-{platform}")
        paths = (*paths, "tests/unit")
    data = CoverageData(basename=os.environ.get("COVERAGE_FILE", str(REPO_ROOT / ".coverage")))
    data.read()
    measured = data.measured_contexts()
    if measured != expected:
        raise RuntimeError(
            f"Missing or mismatched preflight coverage for {platform}: "
            f"expected {sorted(expected)}, got {sorted(measured)}"
        )
    return ["--cov-append", *(f"--ignore={path}" for path in paths)]


def run_pytest(*, application_only: bool = False, preflight: str | None = None) -> int:
    """Run pytest with coverage, matching CI settings exactly.

    :returns: pytest exit code.
    """
    env = os.environ.copy()
    env.setdefault("ASR_NO_MODEL_DOWNLOAD", "1")

    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "tests/",
        "-v",
        "--tb=short",
        "--cov=app",
        "--cov-report=term-missing",
        "--cov-report=xml",
        "--cov-fail-under=50",
        "--fail-on-skip",
        "--durations=25",
    ]
    if application_only:
        cmd.append("--ignore=tests/integration/test_wheel_frontend.py")
    if preflight:
        cmd.extend(_preflight_options(preflight))

    print(f"Running: {' '.join(cmd)}")
    print("-" * 60)

    result = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env)
    return result.returncode


def main(*, application_only: bool = False, preflight: str | None = None) -> int:
    """Entry point.

    :returns: 0 if coverage >= 50%, 1 otherwise.
    """
    print("=" * 60)
    print("  BiliLiveCut CI Coverage Runner")
    print("=" * 60)

    # ── Native extension check ──
    native_loaded, native_msg = check_native_extension()
    status = "OK" if native_loaded else "WARNING"
    print(f"\n  Rust extension: [{status}] {native_msg}")
    if not native_loaded:
        print("  -> Coverage may differ when running the Python fallback")

    # ── Run pytest ──
    print("\n  Running pytest with coverage...")
    exit_code = run_pytest(application_only=application_only, preflight=preflight)

    # ── Parse coverage.xml ──
    data = parse_coverage_xml()
    if data is None:
        print("\n  FATAL: coverage.xml not found or unparseable", file=sys.stderr)
        return exit_code if exit_code != 0 else 1

    statements = data["statements"]
    covered = data["covered"]
    missed = data["missed"]
    pct = data["percentage"]

    # ── Gap analysis ──
    gap_50 = max(0, int(statements * 0.50) - covered + 1)
    gap_51 = max(0, int(statements * 0.51) - covered + 1)

    print()
    print("=" * 60)
    print("  Coverage Diagnostic")
    print("=" * 60)
    print(f"  Statements:     {statements}")
    print(f"  Covered:        {covered}")
    print(f"  Missed:         {missed}")
    print(f"  Coverage:       {pct:.2f}%")
    print(f"  Target 50%:     {gap_50} additional lines needed")
    print(f"  Target 51%:     {gap_51} additional lines needed")
    print()

    coverage_passed = pct >= 50.0
    tests_passed = exit_code == 0
    passed = tests_passed and coverage_passed
    print(f"  Tests:          {'PASS' if tests_passed else f'FAIL (pytest exit={exit_code})'}")
    if coverage_passed:
        print(f"  Coverage gate:  PASS ({pct:.2f}% >= 50.00%)")
    else:
        print(f"  Coverage gate:  FAIL ({pct:.2f}% < 50.00%)")
    print(f"  Overall result: {'PASS' if passed else 'FAIL'}")
    print("=" * 60)

    return 0 if passed else (exit_code or 1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run required tests and the coverage gate")
    parser.add_argument(
        "--application-only",
        action="store_true",
        help="Run application coverage after the separate required sdist/wheel integration step",
    )
    sys.exit(
        main(application_only=parser.parse_args().application_only, preflight=os.environ.pop("BLC_CI_PREFLIGHT", None))
    )
