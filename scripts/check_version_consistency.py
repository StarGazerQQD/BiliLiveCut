"""Check release identity and the independently versioned Rust package lock."""

from __future__ import annotations

import runpy
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging/portable/config"))
from version_loader import TAG_PATTERN, get_full_config  # noqa: E402


def check_documented_version(root: Path, version: str) -> None:
    """核对各入口的版本声明，历史记录和临时构建标签不参与比较。"""
    for path, prefix in (
        ("README.md", "**源码版本 "),
        ("packaging/portable/README.md", "**源码版本 "),
        ("packaging/portable/USER_GUIDE_ZH.md", "适用版本 "),
    ):
        lines = (root / path).read_text(encoding="utf-8").splitlines()
        declarations = [line.removeprefix(prefix).split("`") for line in lines if line.startswith(prefix)]
        if len(declarations) != 1 or len(declarations[0]) < 3:
            raise ValueError(f"{path} 缺少唯一的版本声明")
        tag = declarations[0][1]
        if not TAG_PATTERN.fullmatch(tag) or tag[1:].lower() != version:
            raise ValueError(f"{path} 的版本 {tag!r} 与源码版本 {version} 不一致")


def main() -> int:
    """Validate the package version source, selected release and native lockfile."""
    cfg = get_full_config()
    check_documented_version(ROOT, runpy.run_path(str(ROOT / "app/_source_identity.py"))["RELEASE_VERSION"])
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    if project["tool"]["setuptools"]["dynamic"]["version"]["attr"] != "app._packaging_identity.RELEASE_VERSION":
        raise ValueError("Python package version must use the build identity")
    package = runpy.run_path(str(ROOT / "app/_packaging_identity.py"))
    if (package["RELEASE_VERSION"], package["SOURCE_COMMIT"]) != (cfg["release_version"], cfg["source_commit_full"]):
        raise ValueError("Python package version differs from the selected release")
    rust = ROOT / "tools/native/rust"
    crate = tomllib.loads((rust / "Cargo.toml").read_text(encoding="utf-8"))["package"]
    lock = tomllib.loads((rust / "Cargo.lock").read_text(encoding="utf-8"))
    if not any(p["name"] == crate["name"] and p["version"] == crate["version"] for p in lock["package"]):
        raise ValueError("Rust crate version differs from Cargo.lock")
    print(cfg["version_label"], cfg["source_commit_full"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
