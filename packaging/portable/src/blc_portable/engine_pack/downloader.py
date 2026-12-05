"""独立引擎模型缓存下载脚本。

每个引擎独立下载到持久缓存目录 (.model_cache/)。
支持断点续传，引擎间互不影响。完成后由 build_engine_pack.py 读取缓存构建 ZIP。

用法:
    python download_engines.py              # 下载模型目录中的全部权重
    python download_engines.py qwen3_asr     # 只下载 Qwen3-ASR-0.6B
    python download_engines.py sensevoice    # 只下载 SenseVoice
    python download_engines.py funasr_nano   # 只下载 FunASR-Nano
    python download_engines.py --status      # 查看进度
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

from blc_portable.console import configure_console_encoding
from blc_portable.payload.manifest import RELEASE_VERSION, SOURCE_COMMIT_FULL

PORTABLE_DIR = Path(__file__).resolve().parent.parent.parent.parent
CACHE_DIR = PORTABLE_DIR / ".model_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# ── 模型定义统一来源: packaging/portable/config/model_sources.lock.json ──
# 通过 model_catalog 加载，不再维护独立 ENGINES 列表。


def _load_engine_defs() -> list[dict[str, Any]]:
    """从统一模型目录加载引擎定义，适配下载器格式。

    :returns: 引擎定义列表。
    """
    import sys as _sys

    _CONFIG_DIR = str(PORTABLE_DIR / "config")
    if _CONFIG_DIR not in _sys.path:
        _sys.path.insert(0, _CONFIG_DIR)

    from model_catalog import load_engines

    engines: list[dict[str, Any]] = []
    for e in load_engines():
        d: dict[str, Any] = {
            "engine_id": e.engine_id,
            "engine_name": e.display_name,
            "model_id": e.repository,
            "hub": e.hub,
            "revision": e.resolved_revision if e.resolved_revision else None,
            "cache_dir": _engine_id_to_cache_dir(e.engine_id),
            "target_path": e.target_path,
            "required_files": e.required_files,
            "size_hint": "N/A",
        }
        if e.sub_models:
            d["sub_models"] = [
                {
                    "model_id": s.repository,
                    "revision": s.resolved_revision if s.resolved_revision else None,
                    "name": s.target_subdir if s.target_subdir else s.repository.rsplit("/", 1)[-1],
                }
                for s in e.sub_models
            ]
        if e.third_party_components:
            d["third_party_components"] = [
                {
                    "component_id": component.component_id,
                    "target_subdir": component.target_subdir,
                }
                for component in e.third_party_components
            ]
        engines.append(d)
    return engines


def _engine_id_to_cache_dir(engine_id: str) -> str:
    """引擎 ID → 缓存子目录名映射。"""
    return engine_id


STATE_FILE = CACHE_DIR / "download_state.json"


def _state_identity() -> dict[str, str]:
    """当前发行及锁定模型定义共同限定可续用的下载状态。"""
    definitions = json.dumps(_load_engine_defs(), ensure_ascii=False, sort_keys=True).encode("utf-8")
    return {
        "release_version": RELEASE_VERSION,
        "source_commit": SOURCE_COMMIT_FULL,
        "model_definitions_sha256": hashlib.sha256(definitions).hexdigest(),
    }


def load_state(path: Path | None = None) -> dict[str, Any]:
    """只加载当前发行与模型定义的下载状态；旧记录不自动迁移。"""
    identity = _state_identity()
    state_path = STATE_FILE if path is None else path
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = None
        if (
            isinstance(state, dict)
            and set(state) == {"identity", "downloaded", "progress"}
            and state["identity"] == identity
            and isinstance(state["downloaded"], list)
            and all(isinstance(item, str) for item in state["downloaded"])
            and isinstance(state["progress"], dict)
        ):
            return state
    return {"identity": identity, "downloaded": [], "progress": {}}


def save_state(state: dict[str, Any]) -> None:
    """保存当前下载状态。"""
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def get_engine_dir(engine: dict[str, Any]) -> Path:
    """获取引擎缓存目录。"""
    return CACHE_DIR / str(engine["cache_dir"])


def get_engine_size(engine_dir: Path) -> tuple[int, float]:
    """获取引擎缓存目录的文件数和总大小。

    :returns: (文件数, 大小GB)
    """
    if not engine_dir.exists():
        return 0, 0.0
    fc = sum(1 for _ in engine_dir.rglob("*") if _.is_file())
    ts = sum(f.stat().st_size for f in engine_dir.rglob("*") if f.is_file())
    return fc, ts / (1024**3)


def validate_engine_cache(engine: dict[str, Any]) -> list[str]:
    """校验单个引擎缓存是否符合当前锁文件。"""
    errors: list[str] = []
    engine_dir = get_engine_dir(engine)
    if not engine_dir.is_dir():
        return [f"缓存目录不存在: {engine_dir}"]

    for required_file in engine.get("required_files", []):
        required_path = engine_dir / str(required_file)
        if not required_path.is_file() or required_path.stat().st_size == 0:
            errors.append(f"必需文件缺失或为空: {required_file}")

    for sub_model in engine.get("sub_models", []):
        target_subdir = str(sub_model.get("name", ""))
        subdir = engine_dir / target_subdir
        if not subdir.is_dir() or not any(path.is_file() for path in subdir.rglob("*")):
            errors.append(f"子模型目录缺失或为空: {target_subdir}")

    for component in engine.get("third_party_components", []):
        target_subdir = str(component.get("target_subdir", ""))
        component_dir = engine_dir / target_subdir
        if not component_dir.is_dir() or not any(path.is_file() for path in component_dir.rglob("*")):
            errors.append(f"随附组件目录缺失或为空: {target_subdir}")
    return errors


def show_status() -> None:
    """显示所有引擎下载状态。"""
    print("=" * 60)
    print("  模型缓存下载状态")
    print("=" * 60)
    total_files = 0
    total_gb = 0.0
    for engine in _load_engine_defs():
        engine_dir = get_engine_dir(engine)
        fc, gb = get_engine_size(engine_dir)
        total_files += fc
        total_gb += gb
        cache_errors = validate_engine_cache(engine)
        status = "[OK]" if not cache_errors else "[--]"
        extra = engine.get("size_hint", "")
        print(f"  [{status}] {engine['engine_name']}")
        print(f"         目录: {engine_dir}")
        print(f"         文件: {fc}, 大小: {gb:.2f} GB" + (f" (预计 {extra})" if extra else ""))
    print(f"\n  总计: {total_files} 文件, {total_gb:.2f} GB")


def download_engine(engine: dict[str, Any]) -> bool:
    """下载单个引擎到缓存目录。支持断点续传。

    :param engine: 引擎定义。
    :returns: True 成功。
    """
    engine_dir = get_engine_dir(engine)
    engine_dir.mkdir(parents=True, exist_ok=True)

    model_id = str(engine["model_id"])
    revision = engine.get("revision")
    hub = engine.get("hub", "modelscope")

    print(f"\n  [{engine['engine_id']}] {engine['engine_name']}")
    print(f"  Model ID: {model_id}")
    if revision:
        print(f"  Revision: {revision}")
    print(f"  目标目录: {engine_dir}")

    start = time.time()
    try:
        # 主模型下载
        if hub == "modelscope":
            from blc_portable.model_download import download_ms_model

            download_ms_model(str(engine["engine_id"]), model_id, engine_dir, str(revision) if revision else None)
        elif hub == "huggingface":
            from blc_portable.model_download import download_hf_snapshot, download_with_retry, get_hf_endpoints

            download_with_retry(
                engine=str(engine["engine_id"]),
                model=model_id,
                revision=str(revision) if revision else None,
                endpoints=get_hf_endpoints(),
                operation=lambda endpoint: download_hf_snapshot(
                    model_id, engine_dir, str(revision) if revision else None, endpoint
                ),
            )
        else:
            raise ValueError(f"不支持的模型仓库类型: {hub}")

        # 按目录中的来源和版本准备声明的子模型。
        for sub in engine.get("sub_models", []):
            sub_id = str(sub["model_id"])
            sub_name = str(sub.get("name", sub_id.rsplit("/", 1)[-1]))
            sub_rev = sub.get("revision")
            sub_dir = engine_dir / sub_name
            sub_dir.mkdir(parents=True, exist_ok=True)
            print(f"    子模型: {sub_name} ({sub_id})")
            from blc_portable.model_download import download_ms_model

            download_ms_model(str(engine["engine_id"]), sub_id, sub_dir, str(sub_rev) if sub_rev else None)

    except Exception as e:
        from blc_portable.diagnostics import redact_diagnostic

        elapsed = time.time() - start
        print(f"\n  [FAIL] 下载失败 ({elapsed:.0f}s): {redact_diagnostic(str(e))}")
        return False

    elapsed = time.time() - start
    fc, gb = get_engine_size(engine_dir)
    cache_errors = validate_engine_cache(engine)
    if cache_errors:
        print(f"\n  [FAIL] 缓存校验失败 ({elapsed:.0f}s):")
        for error in cache_errors:
            print(f"    - {error}")
        return False
    print(f"  [OK] 完成 ({elapsed:.0f}s): {fc} 文件, {gb:.2f} GB")

    # 更新状态
    state = load_state()
    if engine["engine_id"] not in state["downloaded"]:
        state["downloaded"].append(engine["engine_id"])
    state["progress"][engine["engine_id"]] = {"files": fc, "size_gb": round(gb, 3), "elapsed_s": int(elapsed)}
    save_state(state)

    return True


def main() -> None:
    """主入口。"""
    configure_console_encoding()
    if "--status" in sys.argv or "-s" in sys.argv:
        show_status()
        return

    # 确定要下载的引擎
    engine_defs = _load_engine_defs()
    targets = [a for a in sys.argv[1:] if not a.startswith("-")]
    if not targets:
        targets = [e["engine_id"] for e in engine_defs]

    print("=" * 60)
    print("  BiliLiveCut Engine Pack — 模型缓存下载")
    print(f"  目标引擎: {', '.join(targets)}")
    print(f"  缓存目录: {CACHE_DIR}")
    print("  下载源: ModelScope + Hugging Face（固定 revision）")
    print("=" * 60)

    failed: list[str] = []
    for engine in engine_defs:
        if engine["engine_id"] not in targets:
            continue

        # 检查是否已下载
        eid = engine["engine_id"]
        state = load_state()
        if eid in state.get("downloaded", []):
            fc, gb = get_engine_size(get_engine_dir(engine))
            cache_errors = validate_engine_cache(engine)
            if not cache_errors:
                print(f"\n  [{eid}] 已缓存，跳过 ({fc} 文件, {gb:.2f} GB)")
                continue
            else:
                print(f"\n  [{eid}] 缓存与当前锁文件不一致，将重新同步:")
                for error in cache_errors:
                    print(f"    - {error}")
                state["downloaded"].remove(eid)
                save_state(state)

        if not download_engine(engine):
            failed.append(eid)

    # 最终报告
    print("\n" + "=" * 60)
    if failed:
        print(f"  失败: {', '.join(failed)}")
        print(f"  已完成: {len(targets) - len(failed)}/{len(targets)}")
        print("  请重试: python download_engines.py " + " ".join(failed))
        sys.exit(1)
    else:
        show_status()
        print("\n  全部下载完成！可执行构建:")
        print("    python build_engine_pack.py --from-cache")
        sys.exit(0)


if __name__ == "__main__":
    main()
