# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for BiliLiveCut Portable Launcher.

内嵌资源:
- source_payload.zip (固定提交的业务源码)
- payload_manifest.json
- engine_pack_info.json (模型包信息，含 CRC32)
- LICENSE (BiliLiveCut 项目 MIT License)
- app_icon.ico (如有)
"""

import json
import os
import sys
from pathlib import Path

_here = Path(SPECPATH).parent  # spec 在 specs/ 下，上溯一级到 packaging/portable/
_project_root = _here.parent.parent

# 入口脚本
_entry = str(_here / "src" / "blc_portable" / "launcher" / "main.py")
# 模块搜索路径
_config_dir = _here / "config"
_pathex = [str(_here / "src"), str(_project_root), str(_config_dir)]

# Payload 资源
_payload_zip = str(_here / "dist" / "payload" / "source_payload.zip")
_manifest = str(_here / "dist" / "payload" / "payload_manifest.json")
sys.path.insert(0, str(_config_dir))
sys.path.insert(0, str(_here / "src"))
from blc_portable.builders import FROZEN_EXCLUDES, PROVISIONER_SOURCES
from version_loader import get_full_config, get_lite_exe_name

# Both the frozen interpreter and its managed Python child receive this snapshot.
_version_path = _here / "build" / "release-identity" / "version.json"
_version_path.parent.mkdir(parents=True, exist_ok=True)
_version_path.write_text(json.dumps(get_full_config(), indent=2), encoding="utf-8")
_version_config = str(_version_path)
_model_sources_lock = str(_config_dir / "model_sources.lock.json")
_bootstrap_wheels_dir = _here / "dist" / "bootstrap-wheels"
_project_license = _here.parent.parent / "LICENSE"
if not _project_license.is_file():
    raise RuntimeError(f"Project license is missing: {_project_license}")

# Engine Pack 信息
_engine_pack_info = str(_here / "resources" / "engine_pack_info.json")

# 构建 datas 列表
_lock_dir = str(_here / "locks")
_lock_files = []
for _lf in sorted(Path(_lock_dir).glob("requirements-runtime-*-win-x64.lock")):
    _lock_files.append((str(_lf), "locks"))
for _lf in sorted(Path(_lock_dir).glob("requirements-torch-*-win-x64.lock")):
    _lock_files.append((str(_lf), "locks"))

_bootstrap_wheels = []
for _wheel in sorted(_bootstrap_wheels_dir.glob("*.whl")):
    _bootstrap_wheels.append((str(_wheel), "bootstrap-wheels"))
if not _bootstrap_wheels:
    raise RuntimeError(f"Lite bootstrap wheels are missing: {_bootstrap_wheels_dir}")

# The model provisioner must be importable by the managed .venv Python.  A
# PyInstaller PYZ is private to the frozen interpreter, so ship audited Python
# sources and their immutable catalog as explicit data files.
_provisioner_sources = []
_provisioner_root = _here / "src"
for _name in PROVISIONER_SOURCES:
    _source = _provisioner_root / "blc_portable" / _name
    _relative_parent = _source.relative_to(_provisioner_root).parent
    _provisioner_sources.append((str(_source), str(Path("provisioner") / _relative_parent)))
for _name in ("__init__.py", "file_locks.py"):
    _provisioner_sources.append((str(_project_root / "config" / _name), "provisioner/config"))

_provisioner_config = []
for _source in sorted(_config_dir.glob("*.py")):
    _provisioner_config.append((str(_source), "provisioner-config"))
for _source in (_version_config, _model_sources_lock):
    _provisioner_config.append((str(_source), "provisioner-config"))

_datas = [
    (_payload_zip, "."),
    (_manifest, "."),
    (_version_config, "."),
    (_model_sources_lock, "."),
    (str(_project_license), "."),
] + _lock_files + _bootstrap_wheels + _provisioner_sources + _provisioner_config

# engine_pack_info.json 存在则嵌入, 不存在则不嵌入 (此-时 CRC32 为空)
if os.environ.get("BLC_OMIT_ENGINE_PACK_INFO") != "1" and Path(_engine_pack_info).exists():
    _datas.append((_engine_pack_info, "."))

a = Analysis(
    [_entry],
    pathex=_pathex,
    binaries=[],
    datas=_datas,
    hiddenimports=[
        "sqlalchemy",
        "model_catalog",
        "version_loader",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Web、分析与模型运行在独立虚拟环境中，冻结端只负责准备和启动。
    excludes=list(FROZEN_EXCLUDES),
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=Path(get_lite_exe_name()).stem,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)
