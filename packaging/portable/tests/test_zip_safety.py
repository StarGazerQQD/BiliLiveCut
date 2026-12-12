"""ZIP 安全测试 — 验证 safe_zip 模块的 Zip Slip/炸弹防御。"""

from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path

import pytest

# 添加模块路径
_portable_dir = Path(__file__).resolve().parent.parent  # portable/
_src_dir = _portable_dir / "src"
import sys

if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))

from blc_portable.archive.safe_zip import (  # noqa: E402
    _default_compression,
    _is_reserved_name,
    _safe_relative_path,
    safe_extract,
)


class TestZipSlip:
    """Zip Slip 防御测试。"""

    @pytest.mark.parametrize(
        ("root", "member", "reason"),
        [
            ("/tmp/root", "/etc/passwd", "绝对路径"),
            ("/tmp/root", "/home/user/file.txt", "绝对路径"),
            (r"C:\tmp", r"D:\evil.exe", "盘符"),
            ("/tmp/root", "../etc/passwd", "路径遍历"),
            ("/tmp/root", "a/../../../../etc/passwd", "路径遍历"),
            ("/tmp/root", "CON/test.txt", "保留设备名"),
            ("/tmp/root", "NUL", "保留设备名"),
            ("/tmp/root", "COM1", "保留设备名"),
        ],
    )
    def test_rejects_unsafe_member(self, root: str, member: str, reason: str) -> None:
        with pytest.raises(RuntimeError, match=reason):
            _safe_relative_path(Path(root), member)

    def test_valid_path(self) -> None:
        result = _safe_relative_path(Path("/tmp/root"), "models/whisper/model.bin")
        assert str(result).endswith("model.bin")

    def test_normal_nested(self) -> None:
        result = _safe_relative_path(Path("/tmp/root"), "app/cli.py")
        assert "app" in str(result)


class TestIsReservedName:
    """保留设备名测试。"""

    @pytest.mark.parametrize("name", ["CON", "NUL", "PRN", "COM9", "LPT1"])
    def test_reserved_name(self, name: str) -> None:
        assert _is_reserved_name(name)

    def test_normal_file(self) -> None:
        assert not _is_reserved_name("model.bin")

    def test_case_insensitive(self) -> None:
        assert _is_reserved_name("con")
        assert _is_reserved_name("nul")


class TestCompressionChoice:
    """压缩策略测试。"""

    @pytest.mark.parametrize(
        ("name", "compression"),
        [
            ("model.bin", zipfile.ZIP_STORED),
            ("model.pt", zipfile.ZIP_STORED),
            ("manifest.json", zipfile.ZIP_DEFLATED),
            ("README.txt", zipfile.ZIP_DEFLATED),
            ("_speedups.pyd", zipfile.ZIP_STORED),
            ("package-1.0-py3-none-any.whl", zipfile.ZIP_STORED),
        ],
    )
    def test_compression_by_filename(self, name: str, compression: int) -> None:
        assert _default_compression(name) == compression


class TestZipExtractCount:
    """ZIP 解压数量和炸弹检测。"""

    def test_normal_extract(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "test.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("a.txt", "hello")
                zf.writestr("b.txt", "world")

            dest = Path(tmpdir) / "out"
            with zipfile.ZipFile(zip_path) as zf:
                extracted = safe_extract(zf, dest)
            assert len(extracted) == 2

    def test_rejects_symlink(self) -> None:
        """ZIP 中的符号链接应被拒绝。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            info = zipfile.ZipInfo("link.txt")
            info.external_attr = 0o120000 << 16  # symlink mode
            zip_path = Path(tmpdir) / "symlink.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr(info, "target")

            dest = Path(tmpdir) / "out"
            with zipfile.ZipFile(zip_path) as zf, pytest.raises(RuntimeError, match="符号链接"):
                safe_extract(zf, dest)


@pytest.mark.parametrize("member", [r"..\out-other\file", "../out-other/file", "link"])
def test_payload_preflights_all_members(tmp_path: Path, member: str) -> None:
    from blc_portable.payload.builder import _safe_extract_zip

    payload = tmp_path / "source.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("first.txt", b"data")
        info = zipfile.ZipInfo(member)
        if member == "link":
            info.external_attr = 0o120000 << 16
        archive.writestr(info, b"target")
    with pytest.raises(RuntimeError):
        _safe_extract_zip(payload, tmp_path / "out")
    assert not (tmp_path / "out/first.txt").exists()
    assert not (tmp_path / "out-other").exists()


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_rejects_unsupported_compression_before_writing(tmp_path: Path, method: int) -> None:
    path = tmp_path / "source.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("plain", b"ok")
        archive.writestr("other", b"data", compress_type=method)
    with zipfile.ZipFile(path) as archive, pytest.raises(RuntimeError, match="压缩方式"):
        safe_extract(archive, tmp_path / "out")
    assert not (tmp_path / "out/plain").exists()


@pytest.mark.parametrize("declared", [2, 8])
def test_checks_actual_decompressed_size(tmp_path: Path, declared: int) -> None:
    path = tmp_path / "source.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("file", b"data")
    with zipfile.ZipFile(path) as archive, pytest.raises(RuntimeError, match="大小|损坏"):
        archive.getinfo("file").file_size = declared
        safe_extract(archive, tmp_path / "out", chunk_size=1)
    assert (tmp_path / "out/file").stat().st_size <= declared


class TestZipBombCount:
    """压缩炸弹文件数检测。"""

    def test_too_many_files(self) -> None:
        """超过文件数上限应拒绝。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "bomb.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                for i in range(1100):
                    zf.writestr(f"file_{i}.txt", "x")

            dest = Path(tmpdir) / "out"
            with zipfile.ZipFile(zip_path) as zf:
                with pytest.raises(RuntimeError, match="文件数"):
                    safe_extract(zf, dest, max_file_count=1000)
