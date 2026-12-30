# ruff: noqa: D100
from __future__ import annotations

import argparse
import hashlib
import os
import stat
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from uuid import uuid4

from filelock import FileLock

CTC_REPO = "csukuangfj/sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01"
CTC_REVISION = "763e4e5169ede1a08c65ee03b20ee6adb797ad0a"
CTC_DEPS = ("torch", "torchaudio", "sentencepiece", "onnxruntime")
CTC_ALGORITHM = 3
CTC_FILES = {
    "model.int8.onnx": (26342340, "68c9c943840f7d9cf3e8a4970ba50f404feb5277f611fa82b7e72267786fa84a"),
    "bbpe.model": (255180, "503204e0690eff065e30d0e01898c9ab06d0e6dc376a741eb6846198f95b2f82"),
}
SPEAKER_REPO = "openEuler/campplus-speaker"
SPEAKER_REVISION = "5a0af9e6c20161bd84a95d827cfd5030dd621f82"
SPEAKER_DEPS = ("torch", "torchaudio", "onnxruntime", "silero_vad")
SPEAKER_FILES = {
    "campplus_zh.onnx": (28281138, "f682b514c05d947ee3fa91cd6ec6c5c7543479a128373fa29b1faedccd21fd11"),
}
BGE_REPO = "Xenova/bge-small-zh-v1.5"
BGE_DEPS = ("tokenizers", "onnxruntime")
BGE_REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
BGE_FILES = {
    "tokenizer.json": (439125, "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"),
    "model_quantized.onnx": (24010842, "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc"),
}
Stamp = tuple[int, int, int, int, int]


class AlignmentIdentity(NamedTuple):
    """转写和渲染共用的本地辅助包身份。"""

    revision: str
    directory: str
    stamps: tuple[Stamp, ...]
    algorithm: int
    missing: tuple[str, ...]


def ctc_directory() -> Path:
    """辅助模型与主引擎分别安装和校验，兼容便携版的模型根目录。"""
    return Path(os.environ.get("BLC_MODELS_DIR") or ".local/models").resolve() / "ctc_zh"


def stamp(path: Path) -> Stamp:
    """内容缓存同时绑定文件身份、长度及两种变更时间。"""
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def alignment_identity() -> AlignmentIdentity:
    """本地断点区分权重、算法和可用依赖，补装后不复用缺少依赖时的结果。"""
    root = ctc_directory()
    try:
        stamps = tuple(stamp(root / name) for name in CTC_FILES)
    except OSError:
        stamps = ()
    missing = tuple(name for name in CTC_DEPS if find_spec(name) is None)
    return AlignmentIdentity(CTC_REVISION, str(root), stamps, CTC_ALGORITHM, missing)


@lru_cache(maxsize=16)
def _verify(path: Path, identity: Stamp, length: int, digest: str) -> None:
    if identity[2] != length:
        raise ValueError(f"{path.name} 大小不符")
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != actual or stamp(path) != identity:
        raise ValueError(f"{path.name} 校验失败")


def verify_ctc(root: Path) -> None:
    """在推理前核对锁定的权重和分词表，拒绝目录外引用。"""
    _verify_package(root, CTC_FILES)


def speaker_directory() -> Path:
    """返回与主引擎独立的本地声纹权重目录。"""
    return ctc_directory().parent / "campplus"


def verify_speakers(root: Path) -> None:
    """验证选装的 CAM++ 权重。"""
    _verify_package(root, SPEAKER_FILES)


def _verify_package(root: Path, files: dict[str, tuple[int, str]]) -> None:
    if root.resolve() != root:
        raise ValueError("辅助模型目录不能是链接")
    for name, (length, digest) in files.items():
        path = root / name
        if path.resolve() != path or not path.is_file():
            raise FileNotFoundError(name)
        _verify(path, stamp(path), length, digest)


def bge_directory() -> Path:
    """可选的本地中文向量模型。"""
    return ctc_directory().parent / "bge_zh"


def verify_bge(root: Path) -> None:
    """分词器与权重必须来自同一版本。"""
    _verify_package(root, BGE_FILES)


def install_ctc(*, force: bool = False) -> None:
    """仅通过显式命令下载，校验后发布独立目录，保留已有文件。"""
    _install(ctc_directory(), CTC_REPO, CTC_REVISION, CTC_FILES, force=force)


def _directory_identity(target: Path) -> tuple[int, int] | None:
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISDIR(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or target.resolve() != target
    ):
        raise ValueError("安装目标必须是普通模型目录")
    return info.st_dev, info.st_ino


def _install(
    target: Path, repo: str, revision: str, files: dict[str, tuple[int, str]], prefix: str = "", *, force: bool = False
) -> None:
    from huggingface_hub import hf_hub_download

    target.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(target) + ".lock", timeout=60):
        original = _directory_identity(target)
        if original is not None:
            try:
                _verify_package(target, files)
            except (FileNotFoundError, ValueError):
                if not force:
                    raise
            else:
                return
        with TemporaryDirectory(dir=target.parent) as temp:
            root = Path(temp)
            package = root / target.name
            package.mkdir()
            for name in files:
                remote = prefix + name if name.endswith(".onnx") else name
                source = hf_hub_download(repo, remote, revision=revision, local_dir=root)
                Path(source).rename(package / name)
            _verify_package(package, files)
            if _directory_identity(target) != original:
                raise RuntimeError("下载期间安装目标发生变化，请重新核对")
            backup = target.with_name(f"{target.name}.backup-{uuid4().hex}")
            if original is not None:
                target.rename(backup)
            try:
                package.rename(target)
                _verify_package(target, files)
            except (OSError, ValueError):
                if not package.exists():
                    target.rename(target.with_name(f"{target.name}.failed-{uuid4().hex}"))
                if original is not None:
                    backup.rename(target)
                raise
            if original is not None:
                print("旧模型目录已保留", backup)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="修复残缺的选装包，保留原目录备份")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--speakers", action="store_true", help="安装本地说话人区分模型")
    group.add_argument("--search", action="store_true", help="安装中文混合检索模型")
    args = parser.parse_args()
    if args.search:
        _install(bge_directory(), BGE_REPO, BGE_REVISION, BGE_FILES, "onnx/", force=args.force)
        print("中文检索模型校验通过", BGE_REVISION)
    elif args.speakers:
        _install(speaker_directory(), SPEAKER_REPO, SPEAKER_REVISION, SPEAKER_FILES, "assets/", force=args.force)
        print("CAM++ 权重校验通过", SPEAKER_REVISION)
    else:
        install_ctc(force=args.force)
        print("中文 CTC 辅助包校验通过", CTC_REVISION)
