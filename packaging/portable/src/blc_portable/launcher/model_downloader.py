"""按需下载 ASR 模型与原子安装。

职责:
* 仅下载内容身份不匹配的 ASR 引擎模型
* 优先国内镜像 (hf-mirror / ModelScope)
* 固定模型 Revision (与 Engine Pack 一致)
* 下载到按内容指纹命名的逐引擎 staging 目录
* 每个引擎独立原子安装，已成功引擎不会因后续失败而回滚
* 跨启动断点续传支持
* 写入下载缓存信息
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

from blc_portable.launcher.progress import emit_progress
from blc_portable.model_download import (
    MODELSCOPE_MIRRORS,
    download_hf_snapshot,
    download_ms_snapshot,
    download_with_retry,
    get_hf_endpoints,
    redact_diagnostic,
)
from blc_portable.payload.manifest import RELEASE_VERSION, SOURCE_COMMIT_FULL

# ── 模型下载定义 ────────────────────────────────────────

ENGINES_TO_DOWNLOAD: list[dict[str, Any]] = []
_RELEASE_SMOKE_PROVIDER_ENV = "BLC_RELEASE_SMOKE_TINY_MODELS"
_RELEASE_SMOKE_FAIL_ENGINE_ENV = "BLC_RELEASE_SMOKE_FAIL_ENGINE"


def _load_catalog_engines(config_dir: Path | None = None) -> list[Any]:
    """Load immutable engine definitions from the bundled model catalog."""
    import sys as _sys

    configured = config_dir or (
        Path(os.environ["BLC_MODEL_CONFIG_DIR"]) if "BLC_MODEL_CONFIG_DIR" in os.environ else None
    )
    resolved_config = configured or Path(__file__).resolve().parents[3] / "config"
    config_path = str(resolved_config.resolve())
    if config_path not in _sys.path:
        _sys.path.insert(0, config_path)

    from model_catalog import load_engines

    return list(load_engines())


def _load_launcher_engines(config_dir: Path | None = None) -> list[dict[str, Any]]:
    """从统一模型目录加载引擎定义。

    :returns: 引擎下载定义列表。
    """
    engines = []
    for e in _load_catalog_engines(config_dir):
        d: dict[str, Any] = {
            "engine_id": e.engine_id,
            "hub": e.hub,
            "model_id": e.repository,
            "repo_id": e.repository,
            "revision": e.resolved_revision if e.resolved_revision else None,
            "target_dir": e.engine_id,
            "description": e.display_name,
            "required_files": list(e.required_files),
            "files": dict(e.files),
            "component_dirs": [c.target_subdir for c in (*e.sub_models, *e.third_party_components)],
        }
        if e.sub_models:
            d["sub_models"] = [
                {
                    "model_id": s.repository,
                    "revision": s.resolved_revision if s.resolved_revision else None,
                    "target_subdir": s.target_subdir if s.target_subdir else s.repository.rsplit("/", 1)[-1],
                }
                for s in e.sub_models
            ]
        engines.append(d)
    return engines


def _damaged_locked_files(target_dir: Path, engine_def: dict[str, Any]) -> list[str]:
    """仅检查已存在且有固定大小和 SHA-256 的下载文件。"""
    from ..engine_pack.installer import compute_sha256

    damaged: list[str] = []
    for relative, expected in engine_def.get("files", {}).items():
        path = target_dir / relative
        if path.is_file() and (path.stat().st_size != expected["size"] or compute_sha256(path) != expected["sha256"]):
            damaged.append(relative)
    return damaged


def _missing_required_files(target_dir: Path, engine_def: dict[str, Any]) -> list[str]:
    """核对当前引擎的必需文件、固定摘要和嵌套组件。"""
    required = [str(item) for item in engine_def.get("required_files", [])]
    missing = [
        relative
        for relative in required
        if not (target_dir / relative).is_file() or (target_dir / relative).stat().st_size == 0
    ]
    missing.extend(_damaged_locked_files(target_dir, engine_def))
    for component in engine_def.get("component_dirs", []):
        if not any(path.is_file() and path.stat().st_size for path in (target_dir / component).rglob("*")):
            missing.append(component)
    return missing


def _staging_complete(
    target_dir: Path,
    marker: Path,
    fingerprint: str,
    engine_def: dict[str, Any],
) -> bool:
    """Validate a completed staging marker before avoiding network access."""
    if not marker.is_file() or _missing_required_files(target_dir, engine_def):
        return False
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    return payload == {
        "release_version": RELEASE_VERSION,
        "source_commit": SOURCE_COMMIT_FULL,
        "content_fingerprint": fingerprint,
    }


def _discard_damaged_downloads(staging_root: Path, target_dir: Path, engine_def: dict[str, Any]) -> None:
    """避免 SDK 根据旧 ETag 复用已证实损坏的暂存文件。"""
    for relative in _damaged_locked_files(target_dir, engine_def):
        damaged = target_dir / relative
        if not target_dir.resolve().is_relative_to(staging_root.resolve()) or not damaged.resolve().is_relative_to(
            target_dir.resolve()
        ):
            raise ValueError("模型文件位于下载暂存区之外")
        damaged.unlink()


def _release_smoke_provider_enabled() -> bool:
    """Return whether the CI-only tiny model provider is explicitly enabled.

    The provider exists only to make the frozen release workflow exercise the
    real online-provisioning orchestration without downloading production-sized
    model repositories.  Refusing it outside CI prevents an end user from
    accidentally installing fixture bytes as real model assets.
    """
    requested = os.environ.get(_RELEASE_SMOKE_PROVIDER_ENV) == "1"
    ci_environment = os.environ.get("CI", "").strip().lower() in {"1", "true"}
    if requested and not ci_environment:
        raise RuntimeError(f"{_RELEASE_SMOKE_PROVIDER_ENV}=1 is restricted to CI release smoke tests")
    return requested


def _materialize_release_smoke_engine(target_dir: Path, engine_def: dict[str, Any]) -> None:
    """Write deterministic tiny files for one release-smoke engine."""
    engine_id = str(engine_def["engine_id"])
    for relative in sorted(str(item) for item in engine_def.get("required_files", [])):
        target = target_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"BLC release smoke fixture: {engine_id}/{relative}\n".encode())
    for component in engine_def.get("component_dirs", []):
        directory = target_dir / component
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "smoke.bin").write_bytes(b"release smoke")


# ── HuggingFace 下载 ──────────────────────────────────────


def _download_hf_model(
    repo_id: str,
    target_dir: Path,
    revision: str | None = None,
    mirror: str | None = None,
) -> None:
    """从 HuggingFace (或镜像) 下载模型。

    使用 huggingface_hub 的 snapshot_download 下载全部文件。

    :param repo_id: 仓库 ID。
    :param target_dir: 目标目录。
    :param revision: 分支/标签/commit。
    :param mirror: 镜像地址 (如 https://hf-mirror.com)。
    :raises ImportError: huggingface_hub 未安装时。
    :raises RuntimeError: 下载失败时。
    """
    download_hf_snapshot(repo_id, target_dir, revision, mirror)


# ── ModelScope 下载 ───────────────────────────────────────


def _download_ms_model(
    model_id: str,
    target_dir: Path,
    revision: str | None,
) -> None:
    """从 ModelScope 下载单个模型。

    使用 modelscope 的 snapshot_download。

    :param model_id: 模型 ID。
    :param target_dir: 目标目录。
    :param revision: 版本。
    :raises ImportError: modelscope 未安装时。
    :raises RuntimeError: 下载失败时。
    """
    download_ms_snapshot(model_id, target_dir, revision, MODELSCOPE_MIRRORS[0])


# ── 进度显示 ──────────────────────────────────────────────


def _print_progress(current: int, total: int, name: str) -> None:
    """输出下载进度。

    :param current: 当前索引 (0-based)。
    :param total: 总数。
    :param name: 当前名称。
    """
    emit_progress("prepare", f"引擎 {current + 1}/{total}：{name}")
    print(f"  引擎 {current + 1}/{total}：准备/下载中 {name}（非文件字节进度）", flush=True)


def _download_locked_model(engine_id: str, hub: str, model_id: str, target_dir: Path, revision: str | None) -> None:
    """围绕 SDK 调用进行有限重试，固定内容身份并保留本地续传目录。"""
    if hub == "huggingface":
        endpoints = get_hf_endpoints()

        def download(endpoint: str) -> None:
            _download_hf_model(model_id, target_dir, revision, endpoint)

    elif hub == "modelscope":
        endpoints = MODELSCOPE_MIRRORS

        def download(endpoint: str) -> None:
            _download_ms_model(model_id, target_dir, revision)

    else:
        raise RuntimeError(f"Unsupported model hub for {engine_id}: {hub}")
    download_with_retry(engine=engine_id, model=model_id, revision=revision, endpoints=endpoints, operation=download)


def _download_ms_components(engine_id: str, target_dir: Path, definition: dict[str, Any]) -> int:
    """主仓库与各子仓库使用各自的版本，返回实际请求的仓库数。"""
    _discard_damaged_downloads(target_dir.parent, target_dir, definition)
    _download_locked_model(
        engine_id, "modelscope", definition["model_id"], target_dir, definition.get("revision") or None
    )
    components = definition.get("sub_models", [])
    for sub in components:
        sub_id = sub["model_id"]
        sub_dir = target_dir / sub.get("target_subdir", sub_id.rsplit("/", 1)[-1])
        sub_dir.mkdir(parents=True, exist_ok=True)
        print(f"    下载子模型: {sub_id}")
        _download_locked_model(engine_id, "modelscope", sub_id, sub_dir, sub.get("revision") or None)
    return 1 + len(components)


# ── 在线下载主入口 ────────────────────────────────────────


def download_all_engines(
    app_root: Path, *, config_dir: Path | None = None, full_rehash: bool = False, optional_models: tuple[str, ...] = ()
) -> dict[str, Any]:
    """按内容身份下载并逐引擎提交当前模型集合。

    :param app_root: 应用根目录。
    :returns: 安-装信息字典。
    :raises RuntimeError: 任何引擎下载或安装失败时。
    """
    print("=" * 60)
    print("  在线供给 ASR 引擎模型 (内容寻址 / 可续传)")
    print("=" * 60)

    engine_defs = _load_launcher_engines(config_dir)
    from ..engine_pack.identity import desired_engine_records, model_set_fingerprint
    from ..engine_pack.installer import (
        check_installed_models,
        install_engine_from_staging,
        reusable_engine_ids,
        selected_engines,
    )

    catalog_engines = selected_engines(app_root / "models", optional_models, catalog=_load_catalog_engines(config_dir))
    expected_ids = {engine.engine_id for engine in catalog_engines}
    by_id = {engine["engine_id"]: engine for engine in engine_defs}
    engine_defs = [by_id[engine.engine_id] for engine in catalog_engines]
    desired = desired_engine_records(catalog_engines)
    reusable, _ = reusable_engine_ids(app_root / "models", full_rehash=full_rehash, desired_engines=catalog_engines)
    if reusable == expected_ids:
        return {
            "source": "already_installed",
            "method": "content_fingerprint",
            "network_requests": 0,
            "engines": sorted(reusable),
            "model_set_fingerprint": model_set_fingerprint(desired),
        }

    staging_root = app_root / ".model-staging" / f"{RELEASE_VERSION}-{SOURCE_COMMIT_FULL}"
    staging_root.mkdir(parents=True, exist_ok=True)
    installed_now: list[str] = []
    resumed: list[str] = []
    network_requests = 0
    total = len(engine_defs)
    release_smoke_provider = _release_smoke_provider_enabled()
    injected_failure = os.environ.get(_RELEASE_SMOKE_FAIL_ENGINE_ENV, "").strip()
    if injected_failure and not release_smoke_provider:
        raise RuntimeError(f"{_RELEASE_SMOKE_FAIL_ENGINE_ENV} requires the CI-only tiny model provider")

    for idx, engine_def in enumerate(engine_defs):
        engine_id = str(engine_def["engine_id"])
        if engine_id in reusable:
            print(f"  [{idx + 1}/{total}] reuse engine by content fingerprint: {engine_id}")
            continue
        fingerprint = str(desired[engine_id]["content_fingerprint"])
        target_dir = staging_root / f"{engine_id}-{fingerprint[:16]}"
        marker = target_dir / ".provision-complete.json"
        desc = str(engine_def.get("description", engine_id))
        _print_progress(idx, total, desc)
        target_dir.mkdir(parents=True, exist_ok=True)

        validation = {**engine_def, "files": {}} if release_smoke_provider else engine_def
        complete = _staging_complete(target_dir, marker, fingerprint, validation)
        if complete:
            resumed.append(engine_id)
            print(f"    reuse completed staging: {target_dir.name}")
        else:
            if injected_failure == engine_id:
                raise RuntimeError(f"Injected release-smoke hub unavailable for engine {engine_id}")
            if release_smoke_provider:
                _materialize_release_smoke_engine(target_dir, engine_def)
                network_requests += 1
            else:
                hub = str(engine_def["hub"])
                if hub == "huggingface":
                    _discard_damaged_downloads(staging_root, target_dir, engine_def)
                    revision = engine_def.get("revision") if engine_def.get("revision") else None
                    _download_locked_model(engine_id, hub, str(engine_def["repo_id"]), target_dir, revision)
                    network_requests += 1
                elif hub == "modelscope":
                    network_requests += _download_ms_components(engine_id, target_dir, engine_def)
                else:
                    raise RuntimeError(f"Unsupported model hub for {engine_id}: {hub}")
            missing = _missing_required_files(target_dir, validation)
            if missing:
                raise RuntimeError(f"Engine {engine_id} download incomplete; missing required files: {missing}")
            marker.write_text(
                json.dumps(
                    {
                        "release_version": RELEASE_VERSION,
                        "source_commit": SOURCE_COMMIT_FULL,
                        "content_fingerprint": fingerprint,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )

        emit_progress("install", engine_id)
        marker.unlink(missing_ok=True)
        install_engine_from_staging(app_root, engine_id, target_dir, desired_engines=catalog_engines)
        installed_now.append(engine_id)

    emit_progress("verify", "全部模型文件 SHA-256")
    complete, errors = check_installed_models(app_root / "models", full_rehash=True, desired_engines=catalog_engines)
    if not complete:
        raise RuntimeError("Online model provisioning incomplete: " + "; ".join(errors[:5]))
    emit_progress("complete", "全部模型校验通过", total, total, "引擎")
    print("  已安装并校验所选模型：" + "、".join(sorted(expected_ids)))
    return {
        "source": "online_download",
        "method": "per_engine_content_addressed",
        "network_requests": network_requests,
        "engines": sorted(expected_ids),
        "installed_engines": installed_now,
        "reused_engines": sorted(reusable),
        "resumed_staging": resumed,
        "model_set_fingerprint": model_set_fingerprint(desired),
        "provider": "release_smoke_tiny" if release_smoke_provider else "production_hubs",
    }


def provision_models(
    app_root: Path,
    *,
    config_dir: Path,
    expected_filename: str,
    expected_crc32: str,
    expected_sha256: str,
    user_engine_pack_path: str | None,
    offline: bool,
    fallback_online: bool,
    repair: bool = False,
    optional_models: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Provision installed models, a local pack, or locked online sources.

    This function is the production helper boundary and is expected to run
    under ``<app_root>/.venv`` rather than the frozen launcher interpreter.
    """
    # 冻结布局将配置放在独立的 provisioner-config 目录；先装载显式目录，
    # 再导入依赖 model_catalog 的本地包校验器，不能依赖源码相对路径。
    catalog = _load_catalog_engines(config_dir)
    from ..engine_pack.installer import (
        EnginePackValidationError,
        check_installed_models,
        find_local_engine_packs,
        install_from_engine_pack,
        selected_engines,
    )

    models_dir = app_root / "models"
    emit_progress("verify", "本地模型内容与文件")
    selected = selected_engines(models_dir, optional_models, catalog=catalog)
    ok, _ = check_installed_models(
        models_dir, full_rehash=repair or bool(user_engine_pack_path), desired_engines=selected
    )
    if ok:
        emit_progress("complete", "复用本地模型（无下载）")
        print("  所选模型已安装，已核对内容指纹")
        return {"source": "already_installed", "method": "content_fingerprint", "network_requests": 0}

    pack_paths = find_local_engine_packs(app_root, expected_filename, user_engine_pack_path)
    pack_errors: list[str] = []
    for pack_path in pack_paths:
        print(f"\n  found local Engine Pack candidate: {pack_path.name}")
        try:
            return install_from_engine_pack(
                app_root,
                pack_path,
                expected_crc32 if pack_path.name == expected_filename else "",
                expected_sha256 if pack_path.name == expected_filename else "",
                desired_engines=selected,
            )
        except EnginePackValidationError as exc:
            pack_errors.append(f"{pack_path}: {exc}")
            if user_engine_pack_path and not fallback_online:
                raise
            print(f"  local_rejected: Engine Pack 未通过结构或内容校验: {exc}")
    if pack_paths:
        print("  no local Engine Pack candidate matched the desired content fingerprints")
    else:
        print("\n  local_not_found: no local Engine Pack found")

    if user_engine_pack_path and not pack_paths and not fallback_online:
        raise EnginePackValidationError(f"指定的 Engine Pack 不存在: {user_engine_pack_path}")
    if offline:
        detail = "\n".join(f"  - {item}" for item in pack_errors)
        raise RuntimeError(
            "Offline mode: no valid local Engine Pack was found and online download is blocked.\n"
            "Provide a content-compatible Engine Pack ZIP or remove --offline."
            + (f"\nCandidate failures:\n{detail}" if detail else "")
        )

    print("  downloading locked engine models online...")
    return download_all_engines(
        app_root,
        config_dir=config_dir,
        full_rehash=repair or bool(user_engine_pack_path),
        optional_models=optional_models,
    )


def _build_parser() -> argparse.ArgumentParser:
    """Build the external provisioning helper argument parser."""
    parser = argparse.ArgumentParser(description="BiliLiveCut model provisioning helper")
    parser.add_argument("--app-root", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--expected-filename", required=True)
    parser.add_argument("--expected-crc32", default="")
    parser.add_argument("--expected-sha256", default="")
    parser.add_argument("--engine-pack")
    parser.add_argument("--with-model", action="append", choices=("qwen3_asr", "sensevoice"), default=[])
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--fallback-online", action="store_true")
    parser.add_argument("--repair", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run provisioning and emit one machine-readable result record."""
    args = _build_parser().parse_args(argv)
    try:
        result = provision_models(
            args.app_root.resolve(),
            config_dir=args.config_dir.resolve(),
            expected_filename=args.expected_filename,
            expected_crc32=args.expected_crc32,
            expected_sha256=args.expected_sha256,
            user_engine_pack_path=args.engine_pack,
            offline=args.offline,
            fallback_online=args.fallback_online,
            repair=args.repair,
            optional_models=tuple(args.with_model),
        )
    except Exception as exc:  # noqa: BLE001 - CLI boundary must preserve third-party root failures
        print(redact_diagnostic(f"BLC_PROVISION_ROOT_EXCEPTION={type(exc).__name__}: {exc}"), file=sys.stderr)
        print(redact_diagnostic(traceback.format_exc()), file=sys.stderr)
        return 1
    result["provisioning_interpreter"] = str(Path(sys.executable).resolve())
    print("BLC_PROVISION_RESULT=" + json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
