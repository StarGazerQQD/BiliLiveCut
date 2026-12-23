"""跨平台验证 POSIX 进程树的终止所有权与重复清理。"""

from __future__ import annotations

import errno
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Protocol
from unittest.mock import Mock

import pytest

from app.analysis.transcription import process_tree
from app.core.supervisor import shutdown_scope


@pytest.fixture()
def posix_signals(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    killpg = Mock()
    kill = Mock()
    monkeypatch.setattr(process_tree, "os", SimpleNamespace(name="posix", killpg=killpg, kill=kill))
    monkeypatch.setattr(process_tree, "signal", SimpleNamespace(SIGKILL=9))
    monkeypatch.setattr(process_tree.psutil, "process_iter", lambda **kwargs: iter(()))
    return killpg, kill


def test_repeated_cleanup_does_not_signal_terminated_group(posix_signals: tuple[Mock, Mock]) -> None:
    killpg, kill = posix_signals
    # Darwin 对只剩僵尸成员的组可能返回 EPERM；不能再次发送已经成功的终止信号。
    killpg.side_effect = [None, PermissionError(errno.EPERM, "no signalable group members")]
    tree = process_tree.ProcessTree(1234)
    tree.terminate()
    tree.terminate()
    killpg.assert_called_once_with(1234, 9)
    kill.assert_not_called()


@pytest.mark.parametrize("parent_gone", [False, True])
def test_missing_group_terminates_starting_process_only_once(
    posix_signals: tuple[Mock, Mock], parent_gone: bool
) -> None:
    killpg, kill = posix_signals
    killpg.side_effect = ProcessLookupError(errno.ESRCH, "group not created")
    if parent_gone:
        kill.side_effect = ProcessLookupError(errno.ESRCH, "process exited")
    tree = process_tree.ProcessTree(1234)
    tree.terminate()
    tree.terminate()
    killpg.assert_called_once_with(1234, 9)
    kill.assert_called_once_with(1234, 9)


def test_real_group_permission_failure_remains_visible_and_retryable(posix_signals: tuple[Mock, Mock]) -> None:
    killpg, kill = posix_signals
    denied = PermissionError(errno.EPERM, "live group permission denied")
    killpg.side_effect = [denied, None]
    tree = process_tree.ProcessTree(1234)
    with pytest.raises(PermissionError) as raised:
        tree.terminate()
    assert raised.value is denied
    kill.assert_not_called()
    tree.terminate()
    tree.terminate()
    assert killpg.call_count == 2


def test_starting_process_permission_failure_remains_retryable(posix_signals: tuple[Mock, Mock]) -> None:
    killpg, kill = posix_signals
    killpg.side_effect = ProcessLookupError(errno.ESRCH, "group not created")
    denied = PermissionError(errno.EPERM, "process permission denied")
    kill.side_effect = [denied, None]
    tree = process_tree.ProcessTree(1234)
    with pytest.raises(PermissionError) as raised:
        tree.terminate()
    assert raised.value is denied
    tree.terminate()
    tree.terminate()
    assert kill.call_count == 2


def test_concurrent_cleanup_sends_one_group_termination(posix_signals: tuple[Mock, Mock]) -> None:
    killpg, kill = posix_signals
    tree = process_tree.ProcessTree(1234)
    with ThreadPoolExecutor(max_workers=4) as executor:
        pending = [executor.submit(tree.terminate) for _ in range(16)]
        for result in pending:
            result.result(timeout=5)
    killpg.assert_called_once_with(1234, 9)
    kill.assert_not_called()


def test_posix_inaccessible_process_does_not_block_owned_group_cleanup(
    posix_signals: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    killpg, _ = posix_signals
    member = SimpleNamespace(pid=4321, info={"status": "running"})
    leader = SimpleNamespace(pid=1234, info={"status": "running"})
    scans = iter([[SimpleNamespace(pid=1), member], [leader], []])
    getpgid = Mock(side_effect=[PermissionError(errno.EPERM, "restricted"), 1234])
    monkeypatch.setattr(process_tree.os, "getpgid", getpgid, raising=False)
    monkeypatch.setattr(process_tree.psutil, "process_iter", lambda **kwargs: iter(next(scans)))
    with shutdown_scope(0):
        process_tree.ProcessTree(1234).terminate()
    assert next(scans, None) is None
    assert getpgid.call_count == 2
    killpg.assert_called_once_with(1234, 9)


def test_expired_shutdown_still_confirms_and_closes_windows_job(
    posix_signals: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = process_tree.ProcessTree(1234)
    active = iter([1, 0])

    class Accounting(Protocol):
        ActiveProcesses: int

    class Reference(Protocol):
        _obj: Accounting

    def query(handle: int, kind: int, data: Reference, size: int, returned: None) -> bool:
        data._obj.ActiveProcesses = next(active)
        return True

    kernel = SimpleNamespace(
        TerminateJobObject=Mock(return_value=True), QueryInformationJobObject=query, CloseHandle=Mock(return_value=True)
    )
    monkeypatch.setattr(process_tree, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(tree, "_kernel", kernel, raising=False)
    tree._handle = 32
    with shutdown_scope(0):
        tree.terminate()
        tree.terminate()
    kernel.CloseHandle.assert_called_once_with(32)
    assert tree._handle is None


def test_posix_signal_requires_physical_exit_confirmation_without_signalling_again(
    posix_signals: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    killpg, _ = posix_signals
    member = SimpleNamespace(pid=1234, info={"status": "running"})
    monkeypatch.setattr(process_tree.os, "getpgid", lambda pid: 1234, raising=False)
    monkeypatch.setattr(process_tree.psutil, "process_iter", lambda **kwargs: iter([member]))
    clock = iter([0, 6, 7])
    monkeypatch.setattr(process_tree, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    tree = process_tree.ProcessTree(1234)
    with pytest.raises(RuntimeError, match="仍有活动成员"):
        tree.terminate()
    assert not tree._terminated
    member.info["status"] = process_tree.psutil.STATUS_ZOMBIE
    tree.terminate()
    assert tree._terminated
    killpg.assert_called_once_with(1234, 9)


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_resume_failure_reclaims_tree_and_preserves_original_error(
    posix_signals: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool
) -> None:
    tree = process_tree.ProcessTree(1234)
    denied = PermissionError("resume denied")
    resume = Mock(side_effect=denied)
    factory = Mock(return_value=SimpleNamespace(resume=resume))
    cleanup = Mock(side_effect=RuntimeError("cleanup unavailable") if cleanup_fails else None)
    monkeypatch.setattr(process_tree, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(process_tree, "psutil", SimpleNamespace(Process=factory, Error=OSError))
    monkeypatch.setattr(tree, "terminate", cleanup)
    with pytest.raises(PermissionError) as raised:
        tree.resume_suspended()
    assert raised.value is denied
    factory.assert_called_once_with(1234)
    cleanup.assert_called_once_with()
    if cleanup_fails:
        assert "cleanup unavailable" in " ".join(denied.__notes__)
