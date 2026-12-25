from __future__ import annotations

import os

from config.service_restart import STARTUP_TOTAL_LIMIT_S, RestartBudget, ServiceReadiness, startup_marker


def test_restart_budget_bounds_repeated_startup_and_short_lived_failures() -> None:
    budget = RestartBudget()
    assert budget.failed() == 1
    budget.observe(ready=True, now=10)
    assert budget.failed() == 2
    budget.observe(ready=True, now=20)
    budget.observe(ready=False, now=90)
    assert budget.failed() == 4
    assert budget.failed() is None


def test_only_continuously_ready_runtime_resets_budget_excluding_cleanup_time() -> None:
    budget = RestartBudget(failures=2)
    budget.observe(ready=True, now=100)
    budget.ended()
    assert budget.failed() == 4
    budget.observe(ready=True, now=2000)
    budget.observe(ready=True, now=2060)
    budget.ended()
    assert budget.failed() == 1


def test_confirmed_stable_runtime_resets_budget_before_http_is_lost() -> None:
    budget = RestartBudget(failures=3)
    budget.observe(ready=True, now=100)
    budget.observe(ready=True, now=159)
    assert budget.failures == 3
    budget.observe(ready=True, now=160)
    assert budget.failures == 0
    budget.observe(ready=False, now=161)
    budget.ended()
    assert budget.failed() == 1


def test_startup_deadline_does_not_restart_after_each_failed_probe() -> None:
    readiness = ServiceReadiness(started_at=100)
    assert readiness.observe(ready=False, now=100) is None
    assert readiness.observe(ready=False, now=159.9) is None
    assert readiness.observe(ready=False, now=160) == "服务首次 HTTP 就绪检查超时"


def test_two_supervisors_follow_only_new_progress_until_first_ready() -> None:
    with startup_marker() as path, startup_marker(str(path)) as inherited:
        outer = ServiceReadiness(0, progress=path)
        inner = ServiceReadiness(1, progress=inherited)
        for now in (50, 100, 150):
            os.utime(path, (now, now))
            for supervisor in (outer, inner):
                assert supervisor.observe(ready=False, now=now) is None
        assert inner.observe(ready=False, now=210) == "服务首次 HTTP 就绪检查超时"
        assert outer.observe(ready=True, now=151) is None
        assert outer.observe(ready=False, now=152) is None
        os.utime(path, (200, 200))
        assert outer.observe(ready=False, now=212) == "服务持续失去 HTTP 响应"
        replacement = ServiceReadiness(220, progress=path)
        assert replacement.observe(ready=False, now=280) == "服务首次 HTTP 就绪检查超时"
        os.utime(path, (300, 300))
        assert replacement.observe(ready=False, now=220 + STARTUP_TOTAL_LIMIT_S) == "服务首次 HTTP 就绪超过启动总期限"
    assert not path.exists()


def test_runtime_http_failure_has_its_own_continuous_deadline() -> None:
    readiness = ServiceReadiness(started_at=100)
    assert readiness.observe(ready=True, now=110) is None
    assert readiness.observe(ready=False, now=1000) is None
    assert readiness.observe(ready=False, now=1059.9) is None
    assert readiness.observe(ready=True, now=1060) is None
    assert readiness.observe(ready=False, now=2000) is None
    assert readiness.observe(ready=False, now=2059.9) is None
    assert readiness.observe(ready=False, now=2060) == "服务持续失去 HTTP 响应"
