"""Portable 构建器 — Lite/Full 发行构建入口。"""

# 模型准备子进程使用独立解释器，必须随包提供这些源码。
PROVISIONER_SOURCES = (
    "__init__.py",
    "atomic_fs.py",
    "diagnostics.py",
    "model_download.py",
    "project_license.py",
    "archive/__init__.py",
    "archive/locks.py",
    "archive/safe_zip.py",
    "engine_pack/__init__.py",
    "engine_pack/identity.py",
    "engine_pack/installer.py",
    "engine_pack/manifest.py",
    "engine_pack/verifier.py",
    "launcher/__init__.py",
    "launcher/model_downloader.py",
    "launcher/progress.py",
    "payload/__init__.py",
    "payload/manifest.py",
)

FROZEN_EXCLUDES = (
    "fastapi",
    "uvicorn",
    "sqlmodel",
    "starlette",
    "pydantic",
    "pydantic_core",
    "PIL",
    "numpy",
    "Cython",
    "cython",
    "pytest",
    "_pytest",
    "tqdm",
)
