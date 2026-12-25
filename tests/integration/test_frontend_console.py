"""使用真实子进程验证前后端分离启动与退出，不接触用户运行目录。"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

import psutil
import pytest

if TYPE_CHECKING:
    from pytest import MonkeyPatch


ServiceSnapshot = dict[tuple[int, float], tuple[psutil.Process, str, int]]
ProcessRoles = dict[tuple[int, float], str | None]


def _service_snapshot(
    parent: psutil.Process, known: ProcessRoles | None = None, *, capture: ProcessRoles | None = None
) -> ServiceSnapshot:
    result = {}
    for child in parent.children(recursive=True):
        try:
            identity = (child.pid, child.create_time())
            try:
                command = child.cmdline()
            except psutil.AccessDenied:
                if not child.is_running() or child.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    continue
                if known is None or identity not in known:
                    raise
                # 已就绪的旧树包含服务和辅助进程，PID 被复用时创建时间会改变。
                role = known[identity]
            else:
                role = (
                    command[3]
                    if command[1:3] == ["-m", "app.cli"] and command[3:4] in (["backend"], ["frontend"])
                    else None
                )
            if capture is not None:
                capture[identity] = role
            if role is not None:
                result[identity] = (child, role, child.ppid())
        except psutil.NoSuchProcess:
            # 旧代正在退出，仍由保留的原进程对象和 wait_procs 验证最终回收。
            continue
    return result


@pytest.mark.parametrize("same_identity", [False, True])
def test_denied_known_service_is_counted_alongside_a_new_service(monkeypatch: MonkeyPatch, same_identity: bool) -> None:
    old = psutil.Process()
    new = old.parent()
    assert new is not None
    known_time = old.create_time() if same_identity else old.create_time() - 1
    known: ProcessRoles = {(old.pid, known_time): "backend"}
    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive: [old, new])

    def cmdline(child: psutil.Process) -> list[str]:
        if child == old:
            raise psutil.AccessDenied(child.pid)
        return [sys.executable, "-m", "app.cli", "frontend"]

    monkeypatch.setattr(psutil.Process, "cmdline", cmdline)
    if same_identity:
        assert _service_snapshot(old, known) == {
            (old.pid, known_time): (old, "backend", old.ppid()),
            (new.pid, new.create_time()): (new, "frontend", new.ppid()),
        }
    else:
        with pytest.raises(psutil.AccessDenied):
            _service_snapshot(old, known)


def test_known_helper_denied_during_recovery_keeps_new_service_visible(monkeypatch: MonkeyPatch) -> None:
    helper = psutil.Process()
    new = helper.parent()
    assert new is not None
    known: ProcessRoles = {}
    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive: [helper])
    monkeypatch.setattr(psutil.Process, "cmdline", lambda child: ["python", "process_guard.py"])
    assert not _service_snapshot(helper, capture=known)
    assert known == {(helper.pid, helper.create_time()): None}

    def cmdline(child: psutil.Process) -> list[str]:
        if child == helper:
            raise psutil.AccessDenied(child.pid)
        return [sys.executable, "-m", "app.cli", "backend"]

    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive: [helper, new])
    monkeypatch.setattr(psutil.Process, "cmdline", cmdline)
    assert _service_snapshot(helper, known) == {(new.pid, new.create_time()): (new, "backend", new.ppid())}


@pytest.mark.parametrize("status", [psutil.STATUS_RUNNING, psutil.STATUS_SLEEPING, psutil.STATUS_STOPPED])
def test_service_snapshot_rejects_partial_result_when_cmdline_is_denied(monkeypatch: MonkeyPatch, status: str) -> None:
    process = psutil.Process()
    other = process.parent()
    assert other is not None
    denied = psutil.AccessDenied(pid=other.pid)
    inspected: list[int] = []

    def children(parent: psutil.Process, recursive: bool = False) -> list[psutil.Process]:
        assert parent == process and recursive
        return [process, other]

    def cmdline(child: psutil.Process) -> list[str]:
        inspected.append(child.pid)
        if child == other:
            raise denied
        return [sys.executable, "-m", "app.cli", "backend"]

    monkeypatch.setattr(psutil.Process, "children", children)
    monkeypatch.setattr(psutil.Process, "cmdline", cmdline)
    monkeypatch.setattr(psutil.Process, "is_running", lambda child: True)
    monkeypatch.setattr(psutil.Process, "status", lambda child: status)
    with pytest.raises(psutil.AccessDenied) as failure:
        _service_snapshot(process)
    assert failure.value is denied
    assert inspected == [process.pid, other.pid]


@pytest.mark.parametrize("state", [psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD, "gone", "reaped"])
def test_service_snapshot_rechecks_denied_process_exit_before_collecting_services(
    monkeypatch: MonkeyPatch, state: str
) -> None:
    process = psutil.Process()
    other = process.parent()
    assert other is not None
    inspected: list[int] = []
    checked: list[int] = []
    original_is_running = psutil.Process.is_running
    original_status = psutil.Process.status

    def children(parent: psutil.Process, recursive: bool = False) -> list[psutil.Process]:
        assert parent == process and recursive
        return [other, process]

    def cmdline(child: psutil.Process) -> list[str]:
        inspected.append(child.pid)
        if child == other:
            raise psutil.AccessDenied(pid=child.pid)
        return [sys.executable, "-m", "app.cli", "backend"]

    def is_running(child: psutil.Process) -> bool:
        if child != other:
            return original_is_running(child)
        checked.append(child.pid)
        return state != "gone"

    def status(child: psutil.Process) -> str:
        if child != other:
            return original_status(child)
        if state == "reaped":
            raise psutil.NoSuchProcess(child.pid)
        return state

    monkeypatch.setattr(psutil.Process, "children", children)
    monkeypatch.setattr(psutil.Process, "cmdline", cmdline)
    monkeypatch.setattr(psutil.Process, "is_running", is_running)
    monkeypatch.setattr(psutil.Process, "status", status)
    assert _service_snapshot(process) == {(process.pid, process.create_time()): (process, "backend", process.ppid())}
    assert inspected == [other.pid, process.pid]
    assert checked == [other.pid]


def test_service_snapshot_rejects_unreadable_exit_state(monkeypatch: MonkeyPatch) -> None:
    process = psutil.Process()
    denied = psutil.AccessDenied(pid=process.pid)
    state_denied = psutil.AccessDenied(pid=process.pid, name="status")

    def children(parent: psutil.Process, recursive: bool = False) -> list[psutil.Process]:
        assert parent == process and recursive
        return [process]

    def cmdline(child: psutil.Process) -> list[str]:
        assert child == process
        raise denied

    def status(child: psutil.Process) -> str:
        assert child == process
        raise state_denied

    monkeypatch.setattr(psutil.Process, "children", children)
    monkeypatch.setattr(psutil.Process, "cmdline", cmdline)
    monkeypatch.setattr(psutil.Process, "is_running", lambda child: True)
    monkeypatch.setattr(psutil.Process, "status", status)
    with pytest.raises(psutil.AccessDenied) as failure:
        _service_snapshot(process)
    assert failure.value is state_denied
    assert state_denied.__context__ is denied


def _service_leaves(
    snapshot: dict[tuple[int, float], tuple[psutil.Process, str, int]],
) -> dict[str, list[psutil.Process]]:
    result = {}
    for role in ("backend", "frontend"):
        members = [(process, parent_pid) for process, kind, parent_pid in snapshot.values() if kind == role]
        parents = {parent_pid for _, parent_pid in members}
        result[role] = [process for process, _ in members if process.pid not in parents]
    return result


def _service_tree(snapshot: dict[tuple[int, float], tuple[psutil.Process, str, int]]) -> list[psutil.Process]:
    owned = {identity: process for identity, (process, _, _) in snapshot.items()}
    for process, _, _ in snapshot.values():
        try:
            descendants = process.children(recursive=True)
        except psutil.NoSuchProcess:
            continue
        for child in descendants:
            try:
                owned[(child.pid, child.create_time())] = child
            except psutil.NoSuchProcess:
                continue
    return list(owned.values())


def _stop_console(process: subprocess.Popen) -> None:
    if process.stdin is not None:
        process.stdin.close()
    elif os.name == "nt":
        process.terminate()
    else:
        process.send_signal(signal.SIGTERM)


def _startup_diagnostics(tmp_path: Path) -> Path:
    diagnostics = tmp_path / "startup-diagnostics"
    diagnostics.mkdir()
    # 在应用和测试 actor 导入前启动堆栈采样，子进程继承相同诊断环境。
    (diagnostics / "sitecustomize.py").write_text(
        "import faulthandler\nfaulthandler.dump_traceback_later(20, repeat=True)\n", encoding="utf-8"
    )
    return diagnostics


def _console_diagnostics(log_path: Path, counter: Path) -> str:
    events = counter.read_text(encoding="utf-8") if counter.exists() else "<not created>"
    return f"{log_path.name}:\n{log_path.read_text(encoding='utf-8')}\n{counter.name}:\n{events}"


def _wait_console_exit(process: subprocess.Popen[bytes], timeout: float, log_path: Path, counter: Path) -> int:
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise AssertionError(_console_diagnostics(log_path, counter)) from error


def test_http_actor_serves_and_stops_without_reverse_dns(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    diagnostics = _startup_diagnostics(tmp_path)
    with (diagnostics / "sitecustomize.py").open("a", encoding="utf-8") as customization:
        customization.write(
            "import socket\ndef reject_reverse_dns(*args, **kwargs):\n"
            "    raise RuntimeError('unexpected reverse DNS before serving')\n"
            "socket.getfqdn = reject_reverse_dns\n"
        )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    counter, log_path = tmp_path / "backend-events.jsonl", tmp_path / "actor.log"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(diagnostics), str(root))), "PYTHONIOENCODING": "utf-8"}
    opener = build_opener(ProxyHandler({}))
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [sys.executable, str(root / "tests/integration/http_service_actor.py"), str(port), str(counter), "clean"],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 25
            while True:
                assert process.poll() is None and time.monotonic() < deadline, _console_diagnostics(log_path, counter)
                try:
                    with opener.open(f"http://127.0.0.1:{port}/auth/status", timeout=0.5) as response:
                        assert response.status == 200
                        break
                except (URLError, TimeoutError):
                    time.sleep(0.05)
            owner = psutil.Process(process.pid)
            owned = [owner, *owner.children(recursive=True)]
            identities = {(child.pid, child.create_time()) for child in owned}
            _stop_console(process)
            assert _wait_console_exit(process, 30, log_path, counter) == 0
            events = [json.loads(line) for line in counter.read_text(encoding="utf-8").splitlines()]
            assert len(events) == 3 and len({item["pid"] for item in events}) == 1
            assert (events[0]["pid"], events[0]["create_time"]) in identities
            assert events[0]["started_at"] <= events[1]["parent_eof_at"] <= events[2]["stopped_at"]
            assert events[2]["exit_code"] == 0
            _, alive = psutil.wait_procs(owned, timeout=5)
            assert not alive
        finally:
            if process.poll() is None:
                if process.stdin is not None and not process.stdin.closed:
                    process.stdin.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@pytest.mark.parametrize(
    "close_during_startup,active_sse",
    [(False, False), (True, False), (False, True)],
    ids=["started", "starting", "active-sse"],
)
def test_supervised_backend_drains_lifespan_when_parent_pipe_closes(
    tmp_path: Path, close_during_startup: bool, active_sse: bool
) -> None:
    """无控制台的宿主关闭管道后，真实后端必须执行正常 lifespan 清理。"""
    root = Path(__file__).resolve().parents[2]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PYTHONPATH": str(root),
        "PYTHONIOENCODING": "utf-8",
        "BLC_APP_ROOT": str(tmp_path),
        "STORAGE_ROOT": str(tmp_path / "storage"),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}",
        "ADMIN_PASSWORD": "",
        "DOCKER_AUTH_ENABLED": "false",
        "BILIBILI_COOKIE": "",
        "ASR_NO_MODEL_DOWNLOAD": "1",
        "TREND_ENABLED": "false",
        "TREND_SCHEDULE_ENABLED": "false",
        "_BLC_PARENT_STDIN": "1",
    }
    opener = build_opener(ProxyHandler({}))
    with (tmp_path / "backend.log").open("w+", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import faulthandler, runpy; "
                "faulthandler.dump_traceback_later(20, repeat=True); "
                "runpy.run_module('app.cli', run_name='__main__', alter_sys=True)",
                "backend",
                "--port",
                str(port),
            ],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
        )
        stream = None
        try:
            if close_during_startup:
                process.stdin.close()
            deadline = time.monotonic() + 30
            while not close_during_startup:
                try:
                    with opener.open(f"http://127.0.0.1:{port}/api/dashboard", timeout=1) as response:
                        assert response.status == 200
                        break
                except (OSError, URLError):
                    if process.poll() is not None or time.monotonic() >= deadline:
                        log.seek(0)
                        pytest.fail(log.read())
                    time.sleep(0.1)
            if active_sse:
                stream = opener.open(f"http://127.0.0.1:{port}/api/events", timeout=3)
                assert stream.headers["Content-Type"].startswith("text/event-stream")
                assert stream.readline().startswith(b"id: ")
            process.stdin.close()
            assert process.wait(timeout=25) == 0
            log.seek(0)
            assert "Web 服务资源已关闭" in log.read()
        finally:
            if stream is not None:
                stream.close()
            if process.poll() is None:
                process.stdin.close()
                process.terminate()
                process.wait(timeout=5)


@pytest.mark.parametrize(
    "command,crash,host,snapshot_denied",
    [
        (command, crash, "127.0.0.1", False)
        for command in ("start", "console")
        for crash in (None, "backend", "frontend")
    ]
    + [("start", None, "127.0.0.2", False), ("start", "backend", "127.0.0.1", True)],
)
def test_console_starts_independent_frontend_and_api_and_cleans_up(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    command: str,
    crash: str | None,
    host: str,
    snapshot_denied: bool,
) -> None:
    root = Path(__file__).resolve().parents[2]
    dist = tmp_path / "frontend"
    dist.mkdir()
    (dist / "index.html").write_text("<main>independent frontend</main>")
    diagnostics = _startup_diagnostics(tmp_path)
    with socket.socket() as probe:
        probe.bind((host, 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(diagnostics), str(root)]),
        "_BLC_PARENT_STDIN": "1",
        "PYTHONIOENCODING": "utf-8",
        "BLC_APP_ROOT": str(tmp_path),
        "STORAGE_ROOT": str(tmp_path / "storage"),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}",
        "ADMIN_PASSWORD": "controlled-local-password" if host != "127.0.0.1" else "",
        "DOCKER_AUTH_ENABLED": "false",
        "BILIBILI_COOKIE": "",
        "ASR_NO_MODEL_DOWNLOAD": "1",
        "TREND_ENABLED": "false",
        "TREND_SCHEDULE_ENABLED": "false",
    }
    opener = build_opener(ProxyHandler({}))
    with (tmp_path / "console.log").open("w+", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "app.cli",
                command,
                "--host",
                host,
                "--port",
                str(port),
                "--frontend-dir",
                str(dist),
            ],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    with opener.open(f"http://{host}:{port}/", timeout=1) as response:
                        assert response.read() == b"<main>independent frontend</main>"
                        break
                except (OSError, URLError):
                    if process.poll() is not None or time.monotonic() >= deadline:
                        log.seek(0)
                        pytest.fail(log.read())
                    time.sleep(0.1)
            with opener.open(f"http://{host}:{port}/auth/status", timeout=3) as response:
                assert json.loads(response.read()) == {"enabled": False}
            if env["ADMIN_PASSWORD"]:
                from base64 import b64encode

                credentials = b64encode(f"admin:{env['ADMIN_PASSWORD']}".encode()).decode()
                opener.addheaders = [("Authorization", f"Basic {credentials}")]
            with opener.open(f"http://{host}:{port}/api/dashboard", timeout=3) as response:
                assert b'"rooms":[]' in response.read()
            with opener.open(f"http://{host}:{port}/api/settings", timeout=3) as response:
                assert json.loads(response.read())["current_web_port"] == port
            deadline = time.monotonic() + 5
            while "前后端已就绪" not in (tmp_path / "console.log").read_text(encoding="utf-8"):
                assert time.monotonic() < deadline, "监管者没有确认实际绑定地址已就绪"
                time.sleep(0.1)
            children = psutil.Process(process.pid).children(recursive=True)
            if crash is not None:
                # Windows venv 的常驻 Python 转发进程也在 descendants 中，只回收服务代次。
                old_snapshot = _service_snapshot(psutil.Process(process.pid))
                leaves = _service_leaves(old_snapshot)
                assert all(len(members) == 1 for members in leaves.values()), leaves
                # 保存服务完整后代，包括退出时会重新归属的 POSIX guardian。
                children = _service_tree(old_snapshot)
                leaves[crash][0].kill()
                denied_reads = 0
                if snapshot_denied:
                    original_cmdline = psutil.Process.cmdline

                    def interrupted_cmdline(child: psutil.Process) -> list[str]:
                        nonlocal denied_reads
                        if denied_reads == 0:
                            denied_reads += 1
                            raise psutil.AccessDenied(pid=child.pid)
                        return original_cmdline(child)

                    monkeypatch.setattr(psutil.Process, "cmdline", interrupted_cmdline)
                deadline = time.monotonic() + 40
                snapshot_error: psutil.AccessDenied | None = None
                while True:
                    assert process.poll() is None, "单个服务异常退出后监管进程不应退出"
                    try:
                        new_snapshot = _service_snapshot(psutil.Process(process.pid))
                        leaves = _service_leaves(new_snapshot)
                        with opener.open(f"http://127.0.0.1:{port}/auth/status", timeout=1) as response:
                            if (
                                response.status == 200
                                and all(len(members) == 1 for members in leaves.values())
                                and old_snapshot.keys().isdisjoint(new_snapshot)
                            ):
                                break
                    except psutil.AccessDenied as exc:
                        # 切代次时可能暂时无法读取命令行，当前轮的部分快照不能用于判定恢复。
                        snapshot_error = exc
                    except (OSError, URLError):
                        pass
                    if time.monotonic() >= deadline:
                        log.seek(0)
                        pytest.fail(f"最后一次进程快照读取异常：{snapshot_error!r}\n{log.read()}")
                    time.sleep(0.1)
                assert denied_reads == int(snapshot_denied)
                _, alive = psutil.wait_procs(children, timeout=5)
                assert not alive, "恢复新一代前必须回收旧所属树"
                children = psutil.Process(process.pid).children(recursive=True)
            _stop_console(process)
            exit_code = process.wait(timeout=25)
            assert exit_code == 0
            _, alive = psutil.wait_procs(children, timeout=5)
            assert not alive, "停止后不能遗留前端或后端进程"
            with socket.socket() as probe:
                assert probe.connect_ex((host, port)) != 0
        finally:
            if process.poll() is None:
                _stop_console(process)
                process.wait(timeout=25)


@pytest.mark.parametrize("mode,exit_code", [("clean", 0), ("failed", 1), ("forced", 1)])
@pytest.mark.parametrize("stop_request", ["pipe", "delegated_pipe", "launcher_signal"])
def test_console_manual_stop_reports_backend_outcome(
    tmp_path: Path, mode: str, exit_code: int, stop_request: str
) -> None:
    root = Path(__file__).resolve().parents[2]
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<main>shutdown regression</main>")
    counter = tmp_path / "backend-events.jsonl"
    diagnostics = _startup_diagnostics(tmp_path)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(diagnostics), str(root), str(root / "packaging/portable/src")]),
        "PYTHONIOENCODING": "utf-8",
        "_BLC_PARENT_STDIN": "1",
        "BLC_APP_ROOT": str(tmp_path),
        "STORAGE_ROOT": str(tmp_path / "storage"),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}",
        "ADMIN_PASSWORD": "",
        "DOCKER_AUTH_ENABLED": "false",
        "BILIBILI_COOKIE": "",
        "ASR_NO_MODEL_DOWNLOAD": "1",
        "TREND_ENABLED": "false",
        "TREND_SCHEDULE_ENABLED": "false",
    }
    if stop_request == "delegated_pipe":
        env["_BLC_RESTART_OWNER"] = "launcher"
    signal_file = tmp_path / "manual-stop"
    command = [
        sys.executable,
        str(root / "tests/integration/console_cleanup_actor.py"),
        str(counter),
        "--backend-stop",
        mode,
    ]
    if stop_request == "launcher_signal":
        command.extend(["--stop-signal-file", str(signal_file)])
    command.extend(["start", "--port", str(port), "--frontend-dir", str(dist)])
    if stop_request == "launcher_signal":
        command = [
            sys.executable,
            "-c",
            "import os,sys; from blc_portable.launcher.main import _run_service; "
            "sys.exit(_run_service(sys.argv[1:], env=dict(os.environ), cwd=os.getcwd()))",
            *command,
        ]
    log_path = tmp_path / "console.log"
    with log_path.open("w", encoding="utf-8") as log, ExitStack() as pipes:
        process = subprocess.Popen(
            command,
            cwd=tmp_path,
            env=env,
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
        )
        assert process.stdin is not None
        pipes.callback(process.stdin.close)
        children: list[psutil.Process] = []
        try:
            deadline = time.monotonic() + 25
            while "前后端已就绪" not in log_path.read_text(encoding="utf-8"):
                assert process.poll() is None and time.monotonic() < deadline, _console_diagnostics(log_path, counter)
                time.sleep(0.1)
            children = psutil.Process(process.pid).children(recursive=True)
            identities = {(child.pid, child.create_time()) for child in children}
            if stop_request == "launcher_signal":
                signal_file.touch()
            else:
                _stop_console(process)
            actual_code = _wait_console_exit(process, 45, log_path, counter)
            exited_at = time.monotonic()
            _, alive = psutil.wait_procs(children, timeout=5)
            assert not alive, "人工停止后必须回收全部所属进程"
            events = [json.loads(line) for line in counter.read_text(encoding="utf-8").splitlines()]
            starts = [event for event in events if "started_at" in event]
            stops = [event for event in events if "parent_eof_at" in event]
            assert len(starts) == len(stops) == 1, events
            assert starts[0]["pid"] == stops[0]["pid"]
            assert (starts[0]["pid"], starts[0]["create_time"]) in identities
            assert starts[0]["started_at"] <= stops[0]["parent_eof_at"] < exited_at
            output = log_path.read_text(encoding="utf-8")
            assert "秒后恢复" not in output
            if mode == "forced":
                assert not any("stopped_at" in event for event in events), events
                assert "强制终止前后端及其子进程" in output
            else:
                finished = [event for event in events if "stopped_at" in event]
                assert len(finished) == 1 and finished[0]["exit_code"] == exit_code, events
                assert stops[0]["parent_eof_at"] <= finished[0]["stopped_at"] < exited_at
            expected_code = 79 if stop_request == "delegated_pipe" and exit_code else exit_code
            assert actual_code == expected_code, output
        finally:
            if process.poll() is None:
                if stop_request == "launcher_signal":
                    signal_file.touch()
                else:
                    _stop_console(process)
                _wait_console_exit(process, 45, log_path, counter)


def test_frontend_alone_serves_build_without_opening_database(tmp_path: Path):
    """独立前端不依赖数据库兼容性；没有后端时页面可用、API 明确返回 502。"""
    from urllib.error import HTTPError

    root = Path(__file__).resolve().parents[2]
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<main>frontend only</main>")
    database = tmp_path / "incompatible.db"
    database.write_bytes(b"existing database must remain untouched")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PYTHONPATH": str(root),
        "PYTHONIOENCODING": "utf-8",
        "BLC_APP_ROOT": str(tmp_path),
        "STORAGE_ROOT": str(tmp_path / "storage"),
        "DATABASE_URL": f"sqlite:///{database}",
        "ADMIN_PASSWORD": "",
        "DOCKER_AUTH_ENABLED": "false",
    }
    opener = build_opener(ProxyHandler({}))
    with (tmp_path / "frontend.log").open("w+", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "app.cli",
                "frontend",
                "--port",
                str(port),
                "--frontend-dir",
                str(dist),
                "--backend",
                "http://127.0.0.1:1",
            ],
            cwd=tmp_path,
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 20
            while True:
                try:
                    with opener.open(f"http://127.0.0.1:{port}/", timeout=1) as response:
                        assert response.read() == b"<main>frontend only</main>"
                        break
                except (OSError, URLError):
                    if process.poll() is not None or time.monotonic() > deadline:
                        log.seek(0)
                        pytest.fail(log.read())
                    time.sleep(0.1)
            with pytest.raises(HTTPError) as failed:
                opener.open(f"http://127.0.0.1:{port}/api/dashboard", timeout=3)
            with failed.value as response:
                assert response.code == 502
            assert failed.value.closed
            assert database.read_bytes() == b"existing database must remain untouched"
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=20)


@pytest.mark.parametrize("supervisor,exit_code", [("console", 1), ("delegated", 78), ("launcher", 1)])
@pytest.mark.parametrize("backend_mode", ["application", "failed"])
def test_start_cleans_up_api_when_frontend_port_is_occupied(
    tmp_path: Path, supervisor: str, exit_code: int, backend_mode: str
) -> None:
    import re

    root = Path(__file__).resolve().parents[2]
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<main>built frontend</main>")
    diagnostics = _startup_diagnostics(tmp_path)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(diagnostics), str(root), str(root / "packaging/portable/src")]),
        "_BLC_PARENT_STDIN": "1",
        "PYTHONIOENCODING": "utf-8",
        "BLC_APP_ROOT": str(tmp_path),
        "STORAGE_ROOT": str(tmp_path / "storage"),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}",
        "ADMIN_PASSWORD": "",
        "DOCKER_AUTH_ENABLED": "false",
        "BILIBILI_COOKIE": "",
        "TREND_ENABLED": "false",
        "TREND_SCHEDULE_ENABLED": "false",
        "ASR_NO_MODEL_DOWNLOAD": "1",
    }
    if supervisor == "delegated":
        env["_BLC_RESTART_OWNER"] = "launcher"
    counter = tmp_path / "backend-events.jsonl"
    with socket.socket() as occupied:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        command = [sys.executable, "-m", "app.cli", "start", "--port", str(port), "--frontend-dir", str(dist)]
        if backend_mode == "failed":
            command = [
                sys.executable,
                str(root / "tests/integration/console_cleanup_actor.py"),
                str(counter),
                "--backend-stop",
                "failed",
                *command[3:],
            ]
        if supervisor == "launcher":
            command = [
                sys.executable,
                "-c",
                "import os, sys; from blc_portable.launcher.main import _run_service; "
                "sys.exit(_run_service(sys.argv[1:], env=dict(os.environ), cwd=os.getcwd()))",
                *command,
            ]
        log_path = tmp_path / "start.log"
        with log_path.open("w+", encoding="utf-8") as log, ExitStack() as pipes:
            process = subprocess.Popen(
                command,
                cwd=tmp_path,
                env=env,
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=log,
            )
            assert process.stdin is not None
            pipes.callback(process.stdin.close)
            try:
                assert _wait_console_exit(process, 30, log_path, counter) == exit_code
                log.seek(0)
                output = log.read()
                if backend_mode == "failed":
                    events = [json.loads(line) for line in counter.read_text(encoding="utf-8").splitlines()]
                    starts = [event for event in events if "started_at" in event]
                    stops = [event for event in events if "stopped_at" in event]
                    assert len(starts) == len(stops) == 1, events
                    assert starts[0]["pid"] == stops[0]["pid"] and stops[0]["exit_code"] == 1, events
                    api_ports = {starts[0]["port"]}
                else:
                    api_ports = {int(value) for value in re.findall(r"http://127\.0\.0\.1:(\d+)", output)} - {port}
                    assert output.count("API 启动中") == 1, output
                assert api_ports, output
                assert "秒后恢复" not in output, output
                for api_port in api_ports:
                    with socket.socket() as probe:
                        assert probe.connect_ex(("127.0.0.1", api_port)) != 0, output
                assert any(
                    message in output.lower()
                    for message in ("address already in use", "winerror 10048", "winerror 10013")
                ), output
            finally:
                if process.poll() is None:
                    _stop_console(process)
                    _wait_console_exit(process, 25, log_path, counter)
