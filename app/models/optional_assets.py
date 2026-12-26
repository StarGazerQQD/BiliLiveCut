# ruff: noqa: D100
from __future__ import annotations

import hashlib
import os
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from filelock import FileLock

CTC_REPO = "csukuangfj/sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01"
CTC_REVISION = "763e4e5169ede1a08c65ee03b20ee6adb797ad0a"
CTC_DEPS = ("torch", "torchaudio", "sentencepiece", "onnxruntime")
CTC_ALGORITHM = 2
CTC_FILES = {
    "model.int8.onnx": (26342340, "68c9c943840f7d9cf3e8a4970ba50f404feb5277f611fa82b7e72267786fa84a"),
    "bbpe.model": (255180, "503204e0690eff065e30d0e01898c9ab06d0e6dc376a741eb6846198f95b2f82"),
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


@lru_cache(maxsize=4)
def _verify(path: Path, identity: Stamp, length: int, digest: str) -> None:
    if identity[2] != length:
        raise ValueError(f"{path.name} 大小不符")
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != actual or stamp(path) != identity:
        raise ValueError(f"{path.name} 校验失败")


def verify_ctc(root: Path) -> None:
    """在推理前核对锁定的权重和分词表，拒绝目录外引用。"""
    if root.resolve() != root:
        raise ValueError("辅助模型目录不能是链接")
    for name, (length, digest) in CTC_FILES.items():
        path = root / name
        if path.resolve() != path or not path.is_file():
            raise FileNotFoundError(name)
        _verify(path, stamp(path), length, digest)


def install_ctc() -> None:
    """仅通过显式命令下载，校验后发布独立目录，保留已有文件。"""
    from huggingface_hub import hf_hub_download

    target = ctc_directory()
    target.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(target) + ".lock", timeout=60):
        if target.exists():
            verify_ctc(target)
            return
        with TemporaryDirectory(dir=target.parent) as temp:
            root = Path(temp)
            package = root / "ctc_zh"
            package.mkdir()
            for name in CTC_FILES:
                source = hf_hub_download(CTC_REPO, name, revision=CTC_REVISION, local_dir=root)
                Path(source).rename(package / name)
            verify_ctc(package)
            package.rename(target)
            verify_ctc(target)


if __name__ == "__main__":
    install_ctc()
    print("中文 CTC 辅助包校验通过", CTC_REVISION)
