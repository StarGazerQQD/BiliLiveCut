from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts import smoke_portable_lite as smoke  # noqa: E402

PREVIOUS_COMMIT = "d9c3ef70bb74afd731245ac28a0ed311b439c21b"
PREVIOUS_EXE = "5aafe9fd7e375e3bd923c19932cea5f7b9f0bab62f1e6ce30712743028d151be"
PREVIOUS_PAYLOAD = "f70ef27cf785e897c42394157365cca47957bc45d4fe2958eeeb0afb18fe7e9b"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_upgrade(previous: Path, full: Path, model_pack: Path, commit: str, release: str) -> None:
    """从正式旧启动器安装，在同一目录升级到候选 Full 并验证修复与离线重启。"""
    if digest(previous) != PREVIOUS_EXE:
        raise ValueError("0.1.20.6 启动器摘要不符")
    with tempfile.TemporaryDirectory(prefix="blc-upgrade-") as tmp:
        root = Path(tmp)
        launcher = root / "BiliLiveCut-Portable.exe"
        shutil.copyfile(previous, launcher)
        port = smoke._available_web_port()
        config = root / "config" / "launcher.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"schema": 1, "web_port": port}), encoding="utf-8")
        subprocess.run([launcher, "--torch-runtime", "cpu"], cwd=root, check=True, timeout=1800)
        pointer = root / "runtime/current.json"
        old = json.loads(pointer.read_bytes())
        assert old["source_commit"] == old["builder_commit"] == PREVIOUS_COMMIT
        assert old["release_version"] == "0.1.20.6-alpha" and old["payload_sha256"] == PREVIOUS_PAYLOAD
        previous_release = root / "runtime/releases" / old["release_id"]
        old_cli = digest(previous_release / "app/cli.py")
        marker = root / "storage/raw/upgrade-check.bin"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(os.urandom(1024))
        protected = {path: digest(path) for path in (marker, config, root / ".env")}

        for directory in ("portable-python", "bin", "vendor"):
            shutil.copytree(full / directory, root / directory, dirs_exist_ok=True)
        shutil.copyfile(full / launcher.name, launcher)
        env = {
            **os.environ,
            "BLC_OFFLINE": "1",
            "BLC_RELEASE_SMOKE_FIXTURE_PACK": "1",
            "PIP_NO_INDEX": "1",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "localhost,127.0.0.1",
        }
        subprocess.run([launcher, "--offline", "--torch-runtime", "cpu"], cwd=root, env=env, check=True, timeout=1200)
        active = json.loads(pointer.read_bytes())
        assert active["source_commit"] == active["builder_commit"] == commit and active["release_version"] == release
        assert active["release_id"] != old["release_id"] and digest(previous_release / "app/cli.py") == old_cli
        assert protected == {path: digest(path) for path in protected}
        python = root / ".venv/Scripts/python.exe"
        subprocess.run([python, "-m", "pip", "check"], cwd=root, env=env, check=True, timeout=120)

        current_cli = root / "runtime/releases" / active["release_id"] / "app/cli.py"
        original = digest(current_cli)
        current_cli.rename(current_cli.with_suffix(".missing"))
        failed = subprocess.run([launcher, "--verify-runtime"], cwd=root, env=env, capture_output=True, timeout=90)
        assert failed.returncode != 0 and b"app/cli.py" in failed.stdout
        subprocess.run(
            [launcher, "--offline", "--repair", "--torch-runtime", "cpu"], cwd=root, env=env, check=True, timeout=1200
        )
        subprocess.run([launcher, "--verify-runtime"], cwd=root, env=env, check=True, timeout=90)
        assert digest(current_cli) == original
        assert json.loads(pointer.read_bytes())["release_id"] == active["release_id"]
        for phase, args in (
            ("install-models", ["--offline", "--engine-pack", str(model_pack)]),
            ("restart", ["--offline"]),
        ):
            smoke._run_phase(launcher, args, root, phase, 450, port, env)
            smoke._wait_port_closed(port)
        assert protected == {path: digest(path) for path in protected}
        print(f"通过旧版升级、离线修复、两次服务启动及持久文件校验：{old['release_id']} -> {active['release_id']}")


if __name__ == "__main__":
    check_upgrade(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve(), *sys.argv[4:])
