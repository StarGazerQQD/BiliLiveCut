"""Source and wheel distribution contracts."""

from __future__ import annotations

import runpy
import shutil
import tomllib
from pathlib import Path

import pytest
import setuptools
from setuptools import Distribution

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pyproject() -> dict:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_web_extra_contains_all_import_time_dependencies() -> None:
    """Installing ``.[web]`` must be sufficient to import the FastAPI app."""
    web = _pyproject()["project"]["optional-dependencies"]["web"]
    names = {requirement.split(">=", 1)[0].lower() for requirement in web}
    assert {"fastapi", "uvicorn[standard]", "python-multipart"} <= names


def test_development_image_paths_no_longer_require_pillow() -> None:
    dev = _pyproject()["project"]["optional-dependencies"]["dev"]
    assert not any(req.lower().startswith("pillow") for req in dev)
    locked = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
    assert "pillow" not in {pkg["name"].lower() for pkg in locked}


def test_wheel_declares_web_assets_as_package_data() -> None:
    """Web and scoring assets are mandatory runtime wheel content."""
    setuptools = _pyproject()["tool"]["setuptools"]
    patterns = set(setuptools["package-data"]["app.web"])
    assert {"ui/*", "ui/**/*"} <= patterns
    assert "config" in setuptools["packages"]["find"]["include"]
    assert {"*.yaml", "*.txt"} <= set(setuptools["package-data"]["config"])


def test_sdist_manifest_contains_runtime_and_audit_inputs() -> None:
    """The source archive must contain Web assets, config, tests and release tooling."""
    manifest = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    for rule in (
        "recursive-include app *.py",
        "recursive-include config *.yaml *.txt",
        "include LICENSE",
        "include frontend/e2e/source-location.mp4",
        "include docs/.vuepress/domutils-compat/package.json",
        "recursive-include packaging *.py *.json *.yaml *.ini *.lock *.in *.spec *.md *.example",
        "recursive-include packaging/portable/licenses *.txt *.md",
        "recursive-include scripts *.py *.json *.mjs *.sh *.bat",
        "recursive-include tests",
        "recursive-include tools",
        "include packaging/docker/Dockerfile",
        "include packaging/docker/uv.toml",
    ):
        assert rule in manifest
    for prune in (
        "prune packaging/portable/.model_cache",
        "prune packaging/portable/build",
        "prune packaging/portable/dist",
        "prune tools/native/rust/target",
        "prune tools/native/cython",
    ):
        assert prune in manifest

    release_workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert ".cursor/rules/*" in release_workflow


def test_local_runtime_and_tool_outputs_are_ignored() -> None:
    """本地 Runtime、覆盖率报告和 IDE 工作区不得进入提交范围。"""
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")

    for pattern in (
        "coverage.xml",
        "/runtime/",
        "*.code-workspace",
        "tools/native/cython/_cython_speedups.c",
        "tools/native/cython/_repeat_speedups.cpp",
    ):
        assert pattern in gitignore


def test_project_and_third_party_license_boundaries() -> None:
    """项目 MIT License 与第三方许可证必须分别声明。"""
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    project = _pyproject()["project"]
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    portable_readme = (REPO_ROOT / "packaging" / "portable" / "README.md").read_text(encoding="utf-8")

    assert license_text.startswith("MIT License\n")
    assert "Copyright (c) 2026 StarGazerQQD" in license_text
    assert "Permission is hereby granted" in license_text
    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE", "tools/native/repeat/vendor/libsais/LICENSE"]
    vendor_license = REPO_ROOT / "tools/native/repeat/vendor/libsais/LICENSE"
    assert "Apache License" in vendor_license.read_text(encoding="utf-8")
    assert "setuptools>=84.2.1" in _pyproject()["build-system"]["requires"]
    for content in (readme, portable_readme):
        assert "Copyright (c) 2026 StarGazerQQD" in content
        assert "项目代码采用" in content
    assert "项目许可证不改变任何第三方条款" in portable_readme


@pytest.mark.parametrize("editable", [False, True])
def test_frontend_build_requires_node_only_for_distributable_wheels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    editable: bool,
) -> None:
    captured: dict = {}
    monkeypatch.setenv("BLC_SKIP_C_EXTENSIONS", "1")
    monkeypatch.setattr(setuptools, "setup", lambda **kwargs: captured.update(kwargs))
    runpy.run_path(str(REPO_ROOT / "setup.py"))
    command = captured["cmdclass"]["build_py"](Distribution({"packages": []}))
    command.ensure_finalized()
    command.build_lib = str(tmp_path / "build")
    command.editable_mode = editable
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    if editable:
        command.run()
    else:
        with pytest.raises(RuntimeError, match="Node.js 24"):
            command.run()
