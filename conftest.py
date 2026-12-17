"""Repository-wide pytest release options."""

from __future__ import annotations

import os

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the fail-closed release option."""
    parser.addoption(
        "--fail-on-skip",
        action="store_true",
        default=False,
        help="fail the test session if any test is skipped",
    )


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """在 CI 超时中断前保留失败用例、阶段和堆栈，不等待会话结束。"""
    if report.failed and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"\nFAILED {report.nodeid} ({report.when})\n{report.longreprtext}", flush=True)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Turn any skip into a release-gating failure when explicitly requested."""
    if not session.config.getoption("--fail-on-skip"):
        return
    terminal = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = terminal.stats.get("skipped", []) if terminal is not None else []
    if skipped:
        if terminal is not None:
            terminal.write_sep("=", f"FAIL: {len(skipped)} skipped test(s) are forbidden by --fail-on-skip", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
