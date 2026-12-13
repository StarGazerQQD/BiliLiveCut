"""Payload 文件白名单 — 定义 ZIP 和 Manifest 共用的唯一文件集合。

所有 Payload 构建（snapshot → ZIP → manifest）必须基于此白名单，
确保三个产物的文件集合完全一致。
"""

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path

# 需从 git archive 提取的目录/文件
PAYLOAD_ITEMS = [
    "app/",
    "frontend/",
    "config/",
    "pyproject.toml",
    "setup.py",
    "setup_c.py",
    ".env.example",
    "LICENSE",
    "tools/native/rust/THIRD_PARTY_NOTICES.md",
    "docs/development/live-source-plugins.md",
    "docs/development/douyin-plugin-handoff.md",
    "plugin/README.md",
    "plugin/manifest.schema.json",
    "plugin/live-source-example/",
]

# 禁止进入 Payload 的路径
EXCLUDE_PATTERNS = [
    "node_modules/",
    "test-results/",
    "playwright-report/",
    ".git",
    ".github",
    "tests/",
    "__pycache__/",
    "*.pyc",
    "storage/",
    ".env",
    ".venv/",
    "build/",
    "dist/",
    "models/",
    "vendor/",
    "bin/",
    "*.log",
    "*.db",
    "*.sqlite3",
    "*.egg-info/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
    ".audit_cache/",
    ".vscode/",
    ".idea/",
    ".DS_Store",
    "Thumbs.db",
    ".git_msg.txt",
    ".gitignore",
]


def should_include(rel_path: str) -> bool:
    """仅允许白名单内的文件，嵌套路径同样排除缓存和构建副产物。"""
    if rel_path.startswith("frontend/") and not rel_path.startswith("frontend/dist/"):
        return False
    if not any(rel_path.startswith(item) if item.endswith("/") else rel_path == item for item in PAYLOAD_ITEMS):
        return False
    parts = rel_path.split("/")
    for index, name in enumerate(parts):
        if index == 1 and (parts[0], name) in {("frontend", "dist"), ("app", "models")}:
            continue
        for pattern in EXCLUDE_PATTERNS:
            if pattern.endswith("/") and index == len(parts) - 1:
                continue
            if fnmatchcase(name, pattern.removesuffix("/")):
                return False
    return True


def get_payload_file_list(staging_dir: Path, *, base_path: Path | None = None) -> list[str]:
    """生成 Payload 文件清单 (相对于 staging_dir 的路径)。

    :param staging_dir: staging 根目录。
    :param base_path: 用于计算相对路径的基准 (默认 staging_dir)。
    :returns: 排序后的文件路径列表。
    """
    base = base_path or staging_dir
    files: list[str] = []
    for p in sorted(staging_dir.rglob("*")):
        if p.is_file():
            # 检查排除模式
            rel = p.relative_to(staging_dir).as_posix()
            if should_include(rel):
                files.append(p.relative_to(base).as_posix() if base != staging_dir else rel)
    return sorted(files)
