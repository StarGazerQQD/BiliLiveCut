"""CLI 子命令 — 系统诊断。"""

from __future__ import annotations

import os
import sqlite3
import subprocess as _subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import click
from rich.console import Console

from app.core.sanitize import safe_exception_summary

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.core.config import Settings

console = Console()


def _report_search(report: Callable[[str, str, str], None]) -> None:
    """离线核对选装检索模型，不依赖转写引擎的选择。"""
    from importlib.util import find_spec

    from app.models.optional_assets import BGE_DEPS, bge_directory, verify_bge

    root = bge_directory()
    if not root.exists() and not root.is_symlink():
        report("INFO", "中文混合检索", "未选装 bge_zh，普通检索不受影响")
        return
    missing = [package for package in BGE_DEPS if find_spec(package) is None]
    if missing:
        report("WARN", "中文混合检索依赖", "缺少 " + ", ".join(missing))
    try:
        verify_bge(root)
    except (OSError, ValueError) as exc:
        report("WARN", "BGE 权重", safe_exception_summary(exc))
    else:
        report("PASS", "BGE 权重", "中文检索模型与分词器校验通过")


def _report_asr(core: Settings, report: Callable[[str, str, str], None]) -> None:
    """按设置中实际选用的引擎、辅助组件和设备逐项诊断。"""
    from importlib.util import find_spec

    asr_backend = core.asr_primary
    retired = asr_backend in {"whisper", "paraformer"}
    report(
        "FAIL" if retired else "PASS",
        "ASR 后端",
        f"{asr_backend} 已停止支持，请在设置中重新选择" if retired else asr_backend,
    )

    # CUDA 配置、NVIDIA 硬件与推理后端的实际可用性是三个不同事实。
    from app.core.asr_devices import probe_device

    roles: list[tuple[str, str, str]] = []
    if asr_backend in {"funasr_nano", "qwen3_asr"}:
        roles.append(("primary", "torch", core.asr_primary_device))
        if core.asr_sensevoice and core.asr_sensevoice_enabled:
            roles.append(("auxiliary", "torch", core.asr_auxiliary_device))
    cache: dict[tuple[str, str], dict[str, str | bool | None]] = {}
    for role, backend, device in roles:
        try:
            key = (backend, device)
            if key not in cache:
                cache[key] = probe_device(backend, device)
            actual = cache[key]
            detail = ", ".join(f"{key}={value}" for key, value in actual.items())
            report(
                "PASS" if actual["ok"] else ("FAIL" if device.startswith("cuda") else "WARN"),
                f"ASR 设备 {role}",
                detail,
            )
        except (OSError, ValueError, _subprocess.SubprocessError) as exc:
            report("FAIL" if device.startswith("cuda") else "WARN", f"ASR 设备 {role}", safe_exception_summary(exc))

    # ── 模型目录
    if core.asr_speaker_labels:
        from app.models.optional_assets import SPEAKER_DEPS, speaker_directory, verify_speakers

        missing = [package for package in SPEAKER_DEPS if find_spec(package) is None]
        if missing:
            report("WARN", "说话人区分依赖", "缺少 " + ", ".join(missing))
        try:
            verify_speakers(speaker_directory())
        except (ValueError, OSError) as exc:
            report("WARN", "CAM++ 权重", safe_exception_summary(exc))
        else:
            report("PASS", "CAM++ 权重", "本地权重校验通过")
    if core.asr_forced_alignment:
        from app.models.optional_assets import CTC_DEPS, ctc_directory, verify_ctc

        missing = [package for package in CTC_DEPS if find_spec(package) is None]
        if missing:
            report("WARN", "中文 CTC 依赖", "缺少 " + ", ".join(missing))
        try:
            verify_ctc(ctc_directory())
        except (ValueError, OSError) as exc:
            report("WARN", "中文 CTC 权重", safe_exception_summary(exc))
        else:
            report("PASS", "中文 CTC 权重", "模型与分词表校验通过")
    configured_models = os.environ.get("BLC_MODELS_DIR", "")
    model_dir = Path(configured_models) if configured_models else None
    if asr_backend == "openai_compatible":
        report("PASS", "模型目录", "使用已配置的远程转写服务")
    elif model_dir and model_dir.is_dir() and not retired:
        for component in [asr_backend, *(["sensevoice"] if len(roles) == 2 else [])]:
            directory = model_dir / component
            weight = directory / ("model.safetensors" if component == "qwen3_asr" else "model.pt")
            report("PASS" if weight.is_file() else "WARN", f"模型权重 {component}", str(weight))
    elif retired:
        return
    elif model_dir:
        report("WARN", "模型目录", str(model_dir) + " 不存在")
    else:
        report("WARN", "模型目录", "未设置 BLC_MODELS_DIR，将使用模型 SDK 缓存")
    if asr_backend in {"funasr_nano", "qwen3_asr"}:
        packages = {"torch", "funasr" if asr_backend == "funasr_nano" else "transformers"}
        if len(roles) == 2:
            packages.add("funasr")
        if core.asr_vad_enabled:
            packages.add("silero_vad")
        for package in sorted(packages):
            available = find_spec(package) is not None
            report("PASS" if available else "WARN", f"ASR 依赖 {package}", "已安装" if available else "缺少依赖")


@click.option("--yes", default=False, is_flag=True, help="跳过交互确认", show_default=True)
def cmd_doctor(
    yes: bool = False,
) -> None:
    """自检命令 — 检查系统环境与依赖是否满足运行要求。

    检查项:
    - Python 版本、FFmpeg/FFprobe
    - 数据库状态 (Schema version/fingerprint/integrity)
    - 磁盘空间、数据目录权限
    - 配置安全性 (ADMIN_PASSWORD)
    - Bilibili API 连通性
    - CPU/GPU 资源

    输出等级: PASS / WARN / FAIL。
    存在 FAIL 时退出码非 0。

    :param yes: 跳过交互确认。
    """
    import os as _os
    import shutil
    import sys as _sys
    import tempfile
    from pathlib import Path as _Path

    from sqlalchemy.engine import make_url

    from app.core.config import settings as _cfg
    from app.db.sqlite_path import sqlite_file

    results: list[dict] = []

    def report(level: str, item: str, detail: str = "") -> None:
        color = {"PASS": "green", "WARN": "yellow", "FAIL": "red"}.get(level, "white")
        symbol = {"PASS": "✓", "WARN": "⚠", "FAIL": "✗", "INFO": "i"}.get(level, "?")
        console.print(f"[{color}]  {symbol}[/{color}] {item}" + (f"  — {detail}" if detail else ""))
        results.append({"level": level, "item": item, "detail": detail})

    console.print("[bold]BiliLiveCut Doctor[/bold]\n")

    # ── Python 版本
    ver = _sys.version_info
    if (ver.major, ver.minor) >= (3, 11):
        report("PASS", "Python 版本", f"{ver.major}.{ver.minor}.{ver.micro}")
    else:
        report("FAIL", "Python 版本", f"{ver.major}.{ver.minor}.{ver.micro} (需 ≥ 3.11)")

    # ── FFmpeg / FFprobe
    ffmpeg = shutil.which(_cfg.ffmpeg_path)
    ffprobe = shutil.which(_cfg.ffprobe_path)
    if ffmpeg:
        report("PASS", "FFmpeg", ffmpeg)
    else:
        report("FAIL", "FFmpeg", "未找到, 录制/渲染不可用")
    if ffprobe:
        report("PASS", "FFprobe", ffprobe)
    else:
        report("WARN", "FFprobe", "未找到, 部分媒体分析功能不可用")

    # ── 数据库
    from app.core.config import get_settings

    asr_configuration = None
    db_path = sqlite_file(make_url(_cfg.database_url))
    if db_path is not None and db_path.exists():
        try:
            from app.db.schema import (
                CURRENT_SCHEMA_VERSION,
                _can_incrementally_migrate_v6,
                legacy_indexes_pending,
                validate_schema,
            )
            from app.db.session import engine

            with engine.connect() as conn:
                ok = validate_schema(conn, allow_legacy_trend_index=True)
                pending = ok and legacy_indexes_pending(conn)
            if pending:
                report("WARN", "数据库 Schema", f"v{CURRENT_SCHEMA_VERSION} 旧索引将在启动时升级")
            elif ok:
                report("PASS", "数据库 Schema", f"v{CURRENT_SCHEMA_VERSION}")
            elif _can_incrementally_migrate_v6(db_path):
                report("WARN", "数据库 Schema", "v6 结构已核对，启动时将先备份再升级")
            else:
                report("FAIL", "数据库 Schema", "结构不兼容，请保留原库并核查日志")
            # Integrity
            with engine.connect() as conn:
                r = conn.exec_driver_sql("PRAGMA integrity_check").fetchone()
                if r and r[0] == "ok":
                    report("PASS", "数据库完整性")
                    if ok:
                        from sqlalchemy.exc import SQLAlchemyError
                        from sqlmodel import Session

                        from app.core.configuration import read_asr_configuration

                        try:
                            with Session(bind=conn) as session:
                                asr_configuration = read_asr_configuration(session)
                        except (SQLAlchemyError, ValueError) as exc:
                            report("FAIL", "ASR 配置", safe_exception_summary(exc))
                else:
                    report("FAIL", "数据库完整性", str(r[0]) if r else "unknown")
        except Exception as exc:
            report("FAIL", "数据库检查", safe_exception_summary(exc, limit=300))
    else:
        report("WARN", "数据库", "内存数据库无持久文件" if db_path is None else "尚未创建 (首次启动时自动创建)")
        asr_configuration = get_settings()
        report("PASS", "ASR 配置来源", "当前环境配置")

    # ── 磁盘空间
    data_dir = _Path(_cfg.storage_root)
    if data_dir.exists():
        try:
            if hasattr(shutil, "disk_usage"):
                usage = shutil.disk_usage(data_dir)
                free_gb = usage.free / (1024**3)
                if free_gb >= 5:
                    report("PASS", "磁盘空间", f"{free_gb:.1f} GB 可用")
                elif free_gb >= 2:
                    report("WARN", "磁盘空间", f"仅 {free_gb:.1f} GB 可用")
                else:
                    report("FAIL", "磁盘空间", f"严重不足: {free_gb:.1f} GB")
        except OSError as exc:
            report("WARN", "磁盘空间", safe_exception_summary(exc))

    # ── 数据目录权限
    try:
        with tempfile.TemporaryFile(dir=data_dir, prefix=".doctor-", mode="w") as test_file:
            test_file.write("test")
        report("PASS", "数据目录权限", str(data_dir))
    except OSError as exc:
        report("FAIL", "数据目录权限", f"无法写入 {data_dir}: {safe_exception_summary(exc)}")

    # ── ADMIN_PASSWORD 安全
    if _cfg.docker_auth_enabled:
        from app.core.docker_auth import AuthStore
        from config.launcher_settings import runtime_app_root

        try:
            auth_state = AuthStore(runtime_app_root()).state()
            if auth_state["setup_required"]:
                report("WARN", "Web 安全", "Docker 管理员尚未初始化，请使用容器日志中的一次性初始化码在网页设密")
            else:
                report("PASS", "Web 安全", "Docker 网页登录已启用，管理接口受认证保护")
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            report("FAIL", "Web 安全", f"Docker 认证存储不可用：{safe_exception_summary(exc)}")
    elif not _cfg.admin_password:
        import socket

        hostname = socket.gethostname()
        has_nonloop = False
        try:
            for info in socket.getaddrinfo(hostname, None):
                addr = info[4][0]
                if not addr.startswith("127.") and addr != "::1":
                    has_nonloop = True
                    break
        except Exception:
            has_nonloop = True
        if has_nonloop:
            report("WARN", "Web 安全", "ADMIN_PASSWORD 为空, 非本机访问将被拒绝")
        else:
            report("WARN", "Web 安全", "ADMIN_PASSWORD 为空 (仅本机可访问)")

    # ── Bilibili API 连通性 (可选)
    try:
        import httpx

        resp = httpx.get("https://api.live.bilibili.com/", timeout=5)
        if resp.status_code < 500:
            report("PASS", "Bilibili API", "连通正常")
        else:
            report("WARN", "Bilibili API", f"HTTP {resp.status_code}")
    except Exception as exc:
        report("WARN", "Bilibili API", f"无法连通: {safe_exception_summary(exc)}")

    # ── CPU/Memory
    try:
        cpu_count = _os.cpu_count() or 0
        report("PASS", "CPU", f"{cpu_count} 核")
    except Exception:
        report("WARN", "CPU", "无法检测")

    # ── GPU
    try:
        from app.core.asr_detection import detect_resources

        res = detect_resources()
        if res.gpu_available:
            vram = res.vram_total_mb / 1024
            report("PASS", "GPU 硬件", f"NVIDIA ({vram:.1f} GB VRAM)；ASR 后端可用性另行检查")
        else:
            report("WARN", "GPU 硬件", "nvidia-smi 未检测到 NVIDIA GPU；不会因此改写 ASR 设备配置")
    except Exception as exc:
        report("WARN", "GPU", safe_exception_summary(exc))

    _report_search(report)
    if asr_configuration is not None:
        _report_asr(asr_configuration, report)
    else:
        report("WARN", "ASR 后端", "有效配置不可用，跳过设备和模型目录检查")

    # ── Uploader
    if db_path is not None and db_path.exists():
        from app.core import settings_store

        try:
            report("PASS", "上传方式", "biliup" if settings_store.biliup_enabled() else "manual")
        except Exception as exc:  # noqa: BLE001 — 诊断逐项汇总，不因坏库丢失前面的结果。
            report("FAIL", "上传方式", safe_exception_summary(exc))
    else:
        report("WARN", "上传方式", "数据库尚未初始化，运行时开关未知")

    # ── 汇总
    console.print("")
    fail_count = sum(1 for r in results if r["level"] == "FAIL")
    warn_count = sum(1 for r in results if r["level"] == "WARN")
    pass_count = sum(1 for r in results if r["level"] == "PASS")

    if fail_count == 0:
        console.print(f"[green]{pass_count} PASS, {warn_count} WARN[/green] — 环境就绪")
    else:
        console.print(f"[red]{fail_count} FAIL, {warn_count} WARN, {pass_count} PASS[/red] — 存在关键问题需修复")
        raise click.exceptions.Exit(code=1)


# 注册列表
DOCTOR_COMMANDS = [
    ("doctor", cmd_doctor, None),
]
