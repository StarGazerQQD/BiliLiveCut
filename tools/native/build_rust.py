"""BiliLiveCut Rust 加速模块编译脚本.

编译带当前解释器 ABI 后缀的 Rust 聚类矩阵与弹幕文本特征扩展。

用法:
    python tools/native/build_rust.py          # 编译并复制到包目录
    python tools/native/build_rust.py --check  # 仅检查 Rust 环境是否可用

可以从仓库根目录或任何工作目录运行 — 脚本自动定位仓库根目录。

前置条件:
    - Rust 工具链 (https://rustup.rs): rustc + cargo
    - Windows: Visual Studio Build Tools (C++ 桌面开发)
    - Linux/Mac: gcc/clang
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path
from typing import TextIO

_HERE = Path(__file__).resolve().parent
# tools/native/ → 仓库根目录
_REPO_ROOT = _HERE.parent.parent
RUST_SRC = _REPO_ROOT / "tools" / "native" / "rust"
TARGET_DIR = _REPO_ROOT / "app" / "accelerators"


def _configure_stream_encoding(stream: TextIO) -> None:
    """将可重配置文本流切换为 UTF-8，并为不可编码字符保留转义回退。"""
    reconfigure = getattr(stream, "reconfigure", None)
    if not callable(reconfigure):
        return
    try:
        reconfigure(encoding="utf-8", errors="backslashreplace")
    except (OSError, TypeError, ValueError):
        # pytest 捕获器或嵌入式宿主可能不允许修改流配置，此时保留宿主设置。
        return


def _configure_console_encoding() -> None:
    """统一 Rust 构建 CLI 的控制台编码，兼容 Windows runner 的 cp1252。"""
    for stream in (sys.stdout, sys.stderr):
        _configure_stream_encoding(stream)


def _extension_suffix() -> str:
    """返回构建解释器的完整 ABI 扩展后缀。"""
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    ending = ".pyd" if sys.platform == "win32" else ".so"
    if not isinstance(suffix, str) or not suffix.endswith(ending) or suffix == ending:
        raise RuntimeError(f"无法确定 Rust 扩展 ABI 后缀，EXT_SUFFIX={suffix!r}")
    return suffix


def abi3_extension_suffix(platform: str | None = None) -> str:
    """返回 Python 3.11+ Stable ABI (``abi3-py311``) 单二进制跨版本扩展后缀。"""
    current_platform = sys.platform if platform is None else platform
    return ".abi3.pyd" if current_platform == "win32" else ".abi3.so"


_LEGACY_NATIVE_PREFIXES = (
    "_c_speedups.",
    "_speedups.",
    "_repeat_speedups.",
    "_cython_speedups.",
)


def prune_stale_native_artifacts(
    destination_dir: Path,
    *,
    keep_names: set[str] | None = None,
) -> list[Path]:
    """清理升级目录中遗留的旧多构建链扩展与过时 ABI 二进制，根除升级残留错配。"""
    if not destination_dir.is_dir():
        return []
    keep = set(keep_names or ())
    removed: list[Path] = []
    for entry in sorted(destination_dir.iterdir()):
        if not entry.is_file():
            continue
        name = entry.name
        lower = name.lower()
        if not (lower.endswith(".pyd") or lower.endswith(".so")):
            continue
        if name in keep:
            continue
        if lower in {"_rust_speedups.pyd", "_rust_speedups.so"} or lower.startswith(_LEGACY_NATIVE_PREFIXES):
            entry.unlink(missing_ok=True)
            removed.append(entry)
        elif keep and lower.startswith("_rust_speedups."):
            entry.unlink(missing_ok=True)
            removed.append(entry)
    return removed


def _library_filename(platform: str | None = None) -> str:
    """返回 Cargo 当前平台的唯一动态库名，禁止将 .d 依赖清单当作库复制。"""
    current_platform = sys.platform if platform is None else platform
    if current_platform == "win32":
        return "_rust_speedups.dll"
    if current_platform == "darwin":
        return "lib_rust_speedups.dylib"
    return "lib_rust_speedups.so"


def _report(message: str) -> None:
    """兼容 setuptools 直接调用，保留宿主的输出编码和真实构建错误。"""
    line = f"  [build_rust] {message}"
    try:
        print(line)
    except UnicodeEncodeError:
        print(line.encode("ascii", errors="backslashreplace").decode("ascii"))


def check_rust() -> bool:
    """检查 Rust/cargo 是否可用。

    :returns: True 如果可用。
    """
    try:
        r = subprocess.run(
            ["cargo", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except FileNotFoundError:
        _report("未检测到 cargo 命令。安装 Rust: https://rustup.rs")
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        _report(f"检测 cargo 异常: {exc}")
        return False
    if r.returncode:
        _report(f"cargo 返回码非零 ({r.returncode}): {r.stderr.strip()}")
        return False
    _report(f"Rust 环境: {r.stdout.strip()}")
    return True


def _cargo_home(env: dict[str, str]) -> Path:
    """按 Cargo 子进程的工作目录解析缓存路径。"""
    path = Path(env.get("CARGO_HOME") or Path.home() / ".cargo")
    return (path if path.is_absolute() else RUST_SRC / path).resolve()


def _inherited_rustflags(env: dict[str, str]) -> list[str]:
    """保留显式参数；无法无损解析 Cargo 配置优先级时拒绝覆盖。"""
    if "CARGO_ENCODED_RUSTFLAGS" in env:
        return env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")
    if "RUSTFLAGS" in env:
        return env["RUSTFLAGS"].split()
    message = (
        "Rust path remapping cannot override configured rustflags. "
        "Pass the complete compiler options through RUSTFLAGS or CARGO_ENCODED_RUSTFLAGS."
    )
    for name in env:
        if name == "CARGO_BUILD_RUSTFLAGS" or (name.startswith("CARGO_TARGET_") and name.endswith("_RUSTFLAGS")):
            raise ValueError(f"{message} Configured source: {name}")
    source = RUST_SRC.resolve()
    config_dirs = [directory / ".cargo" for directory in (source, *source.parents)]
    config_dirs.append(_cargo_home(env))
    for directory in dict.fromkeys(config_dirs):
        # Cargo 同时发现两个文件时使用旧名称 config。
        config_path = directory / "config"
        if not config_path.is_file():
            config_path = directory / "config.toml"
        if not config_path.is_file():
            continue
        with config_path.open("rb") as handle:
            config = tomllib.load(handle)
        tables = [config.get("build", {}), *config.get("target", {}).values()]
        if "include" in config or any("rustflags" in table for table in tables):
            raise ValueError(f"{message} Configured source: {config_path}")
    return []


def _build_environment() -> dict[str, str]:
    """保留调用者编译选项，并从 Rust 依赖与诊断中移除本机构建目录。"""
    env = os.environ.copy()
    env["PYO3_PYTHON"] = sys.executable
    flags = _inherited_rustflags(env)
    roots = (
        (Path.home(), "/build-user"),
        (_cargo_home(env), "/cargo"),
        (_REPO_ROOT, "/blc-source"),
    )
    for path, replacement in roots:
        resolved = path.resolve()
        for prefix in sorted({str(resolved), resolved.as_posix()}):
            flags.append(f"--remap-path-prefix={prefix}={replacement}")
    # 使用 Cargo 的参数分隔格式，含空格的用户目录不会拆成多个 rustc 参数。
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flag for flag in flags if flag)
    return env


def build(
    target_dir: Path | None = None,
    *,
    abi3: bool = False,
    prune_stale: bool = False,
) -> bool:
    """编译 Rust 扩展并复制到目标目录。

    :param target_dir: 可选输出目录；省略时写入默认 ``app/accelerators``。
    :param abi3: 为 True 时输出跨 Python 3.11+ 通用的 ``.abi3.pyd`` / ``.abi3.so`` 文件名。
    :param prune_stale: 为 True 时一并清理目标目录中旧多语言扩展与不匹配的旧 ABI 产物。
    :returns: True 如果编译成功。
    """
    destination_dir = TARGET_DIR if target_dir is None else Path(target_dir)
    if not RUST_SRC.is_dir():
        _report(f"错误: 源码目录不存在 {RUST_SRC}")
        return False

    if not (RUST_SRC / "Cargo.toml").exists():
        _report("错误: 缺少 Cargo.toml")
        return False

    _report(f"编译 Rust 扩展 ({RUST_SRC})…")

    # 仅按当前受支持解释器编译，不绕过 PyO3 的版本检查。
    env = _build_environment()
    result = subprocess.run(
        ["cargo", "build", "--release", "--locked"],
        cwd=RUST_SRC,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if result.returncode != 0:
        _report(f"编译失败 (cargo exit={result.returncode})")
        return False

    _report("编译成功")

    # 使用精确文件名，不接受旧平台产物或 Cargo 生成的 .d 文本清单。
    ext = abi3_extension_suffix() if abi3 else _extension_suffix()
    target = RUST_SRC / (env.get("CARGO_TARGET_DIR") or "target")
    src = target / "release" / _library_filename()
    if not src.is_file():
        _report(f"错误: 未找到编译产物 {src.name}")
        return False

    dst = destination_dir / f"_rust_speedups{ext}"
    destination_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    for legacy in ("_rust_speedups.pyd", "_rust_speedups.so"):
        (destination_dir / legacy).unlink(missing_ok=True)
    if prune_stale:
        prune_stale_native_artifacts(destination_dir, keep_names={dst.name})
    _report(f"复制: {src.name} → {dst}")
    _report("Rust 扩展已就绪 [OK]")
    return True


def main() -> int:
    """入口。

    :returns: 0 = 成功, 1 = 失败。
    """
    _configure_console_encoding()
    print("=" * 60)
    print("  BiliLiveCut Rust 加速模块编译")
    print(f"  仓库根目录: {_REPO_ROOT}")
    print("=" * 60)

    if "--check" in sys.argv:
        return 0 if check_rust() else 1

    if not check_rust():
        print("\n  [build_rust] 提示: 无 Rust 环境,跳过编译。")
        print("  项目将自动使用 app.accelerators.python_fallback 的纯 Python 实现。")
        return 1

    target_override: Path | None = None
    use_abi3 = "--abi3" in sys.argv
    prune_stale = "--prune-stale" in sys.argv
    for idx, arg in enumerate(sys.argv[1:], start=1):
        if arg == "--target-dir":
            if idx + 1 >= len(sys.argv):
                print("  [build_rust] 错误: --target-dir 需要路径参数")
                return 1
            target_override = Path(sys.argv[idx + 1])
        elif arg.startswith("--target-dir="):
            target_override = Path(arg.split("=", 1)[1])

    if not build(target_override, abi3=use_abi3, prune_stale=prune_stale):
        return 1

    print("\n  [build_rust] 完成。启动项目即可享受 Rust 加速。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
