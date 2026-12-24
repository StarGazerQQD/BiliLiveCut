"""真实 sdist → wheel → 安装 → 双端启动的发行回归。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import venv
import zipfile
from pathlib import Path

import pytest

from scripts._check_wheel_assets import check_wheel_assets


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """由源码发行包构建并安装一次 wheel，供启动和插件资源检查共用。"""
    tmp_path = tmp_path_factory.mktemp("wheel")
    root = Path(__file__).resolve().parents[2]
    source = tmp_path / "source"
    source.mkdir()
    for name in ("app", "config", "frontend", "tools", "docs", "plugin"):
        shutil.copytree(
            root / name,
            source / name,
            ignore=shutil.ignore_patterns(
                "node_modules",
                "dist",
                "build",
                "target",
                "__pycache__",
                ".cache",
                ".temp",
                "test-results",
                "playwright-report",
                "*.so",
                "*.pyd",
            ),
        )
    for name in ("setup.py", "pyproject.toml", "MANIFEST.in", "README.md", "LICENSE"):
        shutil.copy2(root / name, source / name)
    shutil.copytree(root / "packaging/docker", source / "packaging/docker")
    stale = source / "frontend" / "dist"
    stale.mkdir()
    (stale / "index.html").write_text("STALE FRONTEND MUST NOT SHIP")
    env = {**os.environ, "BLC_SKIP_C_EXTENSIONS": "1"}
    with (tmp_path / "build.log").open("w+", encoding="utf-8") as log:
        result = subprocess.run(
            [sys.executable, "-m", "build", "--no-isolation"], cwd=source, env=env, stdout=log, stderr=log, timeout=600
        )
        log.seek(0)
        assert result.returncode == 0, log.read()[-12000:]
    with tarfile.open(next((source / "dist").glob("*.tar.gz"))) as sdist:
        for fixture in (
            Path("frontend/e2e/source-location.mp4"),
            Path("packaging/docker/uv.toml"),
            Path("docs/.vuepress/components/TechHome.vue"),
            Path("docs/.vuepress/public/logo.svg"),
            Path("docs/.vuepress/domutils-compat/package.json"),
            Path("docs/.vuepress/domutils-compat/index.mjs"),
            Path("docs/package-lock.json"),
        ):
            [member] = [entry for entry in sdist.getmembers() if Path(entry.name).parts[1:] == fixture.parts]
            stream = sdist.extractfile(member)
            assert stream is not None
            with stream:
                assert stream.read() == (root / fixture).read_bytes()
    wheel = next((source / "dist").glob("*.whl"))
    check_wheel_assets(wheel)
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert b"STALE FRONTEND" not in archive.read("app/web/ui/index.html")
        assert "app/web/ui/media-auth.js" in names
        scripts = [name for name in names if name.startswith("app/web/ui/assets/") and name.endswith(".js")]
        assert scripts
        # 按 Vite 的 500 kB 阈值核对每个脚本，使用压入 wheel 前的字节数。
        for name in scripts:
            size = archive.getinfo(name).file_size
            assert size <= 500_000, f"{name} 超过 500 kB（{size} 字节）"
        assert any(name.startswith("app/web/ui/assets/") and name.endswith(".css") for name in names)
        assert not any(name.startswith(("app/web/templates/", "app/web/static/", "frontend/")) for name in names)
    environment = tmp_path / "installed"
    venv.EnvBuilder(with_pip=True).create(environment)
    site = environment / (
        "Lib/site-packages"
        if os.name == "nt"
        else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    )
    # 复用测试环境已经安装的依赖；wheel 自身包位于它们之前，-I 仍排除源码路径。
    (site / "test-runtime-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n", encoding="utf-8")
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        [str(python), "-m", "pip", "install", "--no-deps", "--force-reinstall", str(wheel)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return environment


def test_installed_plugin_contract_links_resolve_to_original_documents(installed_wheel: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    shared = installed_wheel / "share/bili-live-cut"
    originals = {
        name: root / "docs/development" / name for name in ("live-source-plugins.md", "douyin-plugin-handoff.md")
    }
    contract_links = 0
    for readme in (shared / "plugin").rglob("README.md"):
        assert readme.read_bytes() == (root / readme.relative_to(shared)).read_bytes()
        for href in re.findall(r"\]\(([^)]+)\)", readme.read_text(encoding="utf-8")):
            relative = href.split("#", maxsplit=1)[0]
            original = originals.get(Path(relative).name)
            if original is None:
                continue
            installed = (readme.parent / relative).resolve()
            assert installed.is_relative_to(shared.resolve())
            assert installed.is_file(), f"{readme.name}: {href}"
            assert installed.read_bytes() == original.read_bytes()
            contract_links += 1
    assert contract_links >= 3


def test_sdist_builds_wheel_with_fresh_frontend_and_runs_without_node(installed_wheel: Path, tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    python = installed_wheel / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = {**os.environ, "BLC_SKIP_C_EXTENSIONS": "1"}
    # -I 排除源码 PYTHONPATH，确保运行来自刚安装的 wheel。
    result = subprocess.run(
        [str(python), "-I", str(root / "scripts/smoke_wheel_frontend.py")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "wheel frontend smoke OK" in result.stdout
