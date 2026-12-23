#!/usr/bin/env python3
"""Audit Portable and Docker runtime locks and fail closed on scan errors."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import InvalidWheelFilename, parse_wheel_filename
from packaging.version import InvalidVersion, Version

if __package__:
    from scripts.check_pip_audit_exemptions import (
        AuditReport,
        AuditReportError,
        canonicalize_name,
        check_exemptions,
        load_exemptions,
        parse_audit_report,
    )
else:
    from check_pip_audit_exemptions import (
        AuditReport,
        AuditReportError,
        canonicalize_name,
        check_exemptions,
        load_exemptions,
        parse_audit_report,
    )

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCK_DIR = REPO_ROOT / "packaging" / "portable" / "locks"
CPU_LOCKS = (
    LOCK_DIR / "requirements-runtime-py311-win-x64.lock",
    LOCK_DIR / "requirements-runtime-py312-win-x64.lock",
)
DEFAULT_LOCKS = (
    *CPU_LOCKS,
    *(
        LOCK_DIR / f"requirements-torch-{cuda}-{abi}-win-x64.lock"
        for cuda in ("cu126", "cu130")
        for abi in ("py311", "py312")
    ),
    REPO_ROOT / "packaging" / "docker" / "requirements-cpu.lock",
    REPO_ROOT / "packaging" / "docker" / "requirements-system.lock",
)
LOCK_ENTRY_PATTERN = re.compile(r"^(?P<name>[^=\s]+)==(?P<version>\S+)\s+--hash=sha256:[0-9a-f]{64}")
AUDIT_ATTEMPTS = 3
AUDIT_RETRY_DELAY_SECONDS = 2


def locked_dependencies(lock_path: Path) -> frozenset[tuple[str, str]]:
    """Return all normalized package/version pairs from one strict lock."""
    dependencies: set[tuple[str, str]] = set()
    for raw_line in lock_path.read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        if not raw_line or raw_line.startswith("#"):
            continue
        match = LOCK_ENTRY_PATTERN.match(raw_line)
        if match:
            item = (canonicalize_name(match.group("name")), match.group("version"))
        else:
            direct = re.fullmatch(r"(.+?)\s+--hash=sha256:[0-9a-f]{64}", raw_line.strip())
            if direct is None:
                raise AuditReportError(f"Invalid strict lock entry in {lock_path.name}: {raw_line}")
            try:
                requirement = Requirement(direct[1])
            except InvalidRequirement as exc:
                raise AuditReportError(f"Invalid wheel requirement in {lock_path.name}") from exc
            if not requirement.url or requirement.marker or requirement.extras:
                raise AuditReportError(f"Invalid direct wheel requirement: {requirement.name}")
            try:
                name, version, _build, _tags = parse_wheel_filename(unquote(Path(urlsplit(requirement.url).path).name))
            except InvalidWheelFilename as exc:
                raise AuditReportError(f"Invalid wheel filename in {lock_path.name}") from exc
            if canonicalize_name(requirement.name) != canonicalize_name(name):
                raise AuditReportError("Direct wheel name does not match its package")
            item = (canonicalize_name(name), str(version))
        if item in dependencies:
            raise AuditReportError(f"Duplicate lock entry in {lock_path.name}: {item[0]}=={item[1]}")
        dependencies.add(item)
    if not dependencies:
        raise AuditReportError(f"Runtime lock is empty: {lock_path}")
    return frozenset(dependencies)


def _run_audit_with_retries(
    command: list[str], lock_path: Path
) -> tuple[subprocess.CompletedProcess[str], AuditReport] | None:
    """Run pip-audit with bounded retries when no valid JSON report is produced."""
    last_error = "pip-audit did not run"
    last_stderr = ""
    for attempt in range(1, AUDIT_ATTEMPTS + 1):
        try:
            result = subprocess.run(
                command,
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            last_error = str(exc)
            last_stderr = ""
        else:
            last_stderr = result.stderr.strip()
            try:
                return result, parse_audit_report(result.stdout)
            except AuditReportError as exc:
                last_error = str(exc)

        if attempt < AUDIT_ATTEMPTS:
            print(
                f"WARN {lock_path.name}: pip-audit attempt {attempt}/{AUDIT_ATTEMPTS} "
                f"produced no valid report ({last_error}); retrying",
                file=sys.stderr,
            )
            time.sleep(AUDIT_RETRY_DELAY_SECONDS * attempt)

    print(f"FAIL {lock_path.name}: {last_error}", file=sys.stderr)
    if last_stderr:
        print(last_stderr, file=sys.stderr)
    return None


def _audit_versions(locked: frozenset[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    """仅将已知 PyTorch 构建后缀映射到公开公告版本，保留完整安装锁。"""
    public: dict[str, str] = {}
    for name, raw in locked:
        try:
            version = Version(raw)
        except InvalidVersion as exc:
            raise AuditReportError(f"Invalid locked version: {name}=={raw}") from exc
        if version.local and not (name in {"torch", "torchaudio"} and version.local in {"cpu", "cu126", "cu130"}):
            raise AuditReportError(f"Unsupported local version: {name}=={raw}")
        if name in public:
            raise AuditReportError(f"Multiple locked versions for {name}")
        public[name] = version.public
    return frozenset(public.items())


def audit_lock(lock_path: Path) -> bool:
    """Run pip-audit for one lock and validate complete, exempted results."""
    locked = locked_dependencies(lock_path)
    expected = _audit_versions(locked)
    for name, version in sorted(locked - expected):
        print(f"INFO {lock_path.name}: {name}=={version} -> public version {dict(expected)[name]}")
    command = [
        sys.executable,
        "-m",
        "pip_audit",
        "--strict",
        "--disable-pip",
        "--no-deps",
        "--format",
        "json",
        "--requirement",
        str(lock_path),
    ]
    # pip-audit 的无安装模式按确定的名称/版本查询，不重新解析或下载大型直接 URL wheel。
    with tempfile.TemporaryDirectory(prefix="blc-runtime-audit-") as temporary:
        normalized = Path(temporary) / "requirements.txt"
        normalized.write_text("".join(f"{name}=={version}\n" for name, version in sorted(expected)), encoding="utf-8")
        command[-1] = str(normalized)
        scan = _run_audit_with_retries(command, lock_path)
    if scan is None:
        return False
    result, report = scan

    if report.dependencies != expected:
        missing = sorted(expected - report.dependencies)
        unexpected = sorted(report.dependencies - expected)
        print(f"FAIL {lock_path.name}: pip-audit report does not cover the complete lock", file=sys.stderr)
        if missing:
            print(f"  Missing: {missing}", file=sys.stderr)
        if unexpected:
            print(f"  Unexpected: {unexpected}", file=sys.stderr)
        return False
    if result.returncode not in (0, 1):
        print(f"FAIL {lock_path.name}: pip-audit exited with {result.returncode}", file=sys.stderr)
        if result.stderr.strip():
            print(result.stderr.strip(), file=sys.stderr)
        return False
    if result.returncode == 0 and report.vulnerabilities:
        print(f"FAIL {lock_path.name}: pip-audit returned success with vulnerabilities", file=sys.stderr)
        return False
    if result.returncode == 1 and not report.vulnerabilities:
        print(f"FAIL {lock_path.name}: pip-audit failed without a vulnerability report", file=sys.stderr)
        if result.stderr.strip():
            print(result.stderr.strip(), file=sys.stderr)
        return False

    exemptions = load_exemptions()
    covered, uncovered = check_exemptions(report.vulnerabilities, exemptions)
    if not covered:
        print(f"FAIL {lock_path.name}: {len(uncovered)} unexempted vulnerabilities", file=sys.stderr)
        for item in uncovered:
            print(f"  {item}", file=sys.stderr)
        return False

    status = "clean" if not report.vulnerabilities else f"{len(report.vulnerabilities)} explicitly exempted"
    print(f"PASS {lock_path.name}: {len(expected)} dependencies, {status}")
    return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse optional explicit lock paths for tests and diagnostics."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("locks", nargs="*", type=Path, default=list(DEFAULT_LOCKS))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Audit every requested lock sequentially."""
    args = parse_args(argv)
    try:
        results = [audit_lock(path.resolve()) for path in args.locks]
    except (AuditReportError, FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        print(f"Runtime lock audit failed: {exc}", file=sys.stderr)
        return 2
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
