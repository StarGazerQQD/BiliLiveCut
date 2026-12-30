from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.commands.doctor import _report_search
from app.models import optional_assets as assets


def test_five_model_files_reuse_hashes_and_reject_same_length_replacement(tmp_path: Path) -> None:
    files = {}
    for i in range(5):
        name = f"{i}.onnx"
        data = bytes([i])
        (tmp_path / name).write_bytes(data)
        files[name] = (1, hashlib.sha256(data).hexdigest())
    assets._verify_package(tmp_path, files)
    before = assets._verify.cache_info()
    assets._verify_package(tmp_path, files)
    assert assets._verify.cache_info().hits == before.hits + 5
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"x")
    replacement.replace(tmp_path / "0.onnx")
    with pytest.raises(ValueError, match="校验失败"):
        assets._verify_package(tmp_path, files)


def test_doctor_distinguishes_optional_and_incomplete_search_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    reports: dict[str, str] = {}

    def report(level: str, item: str, _detail: str) -> None:
        reports[item] = level

    _report_search(report)
    assert reports == {"中文混合检索": "INFO"}
    assets.bge_directory().mkdir()
    _report_search(report)
    assert reports["BGE 权重"] == "WARN"


@pytest.mark.parametrize("failure", ["none", "checksum", "rename"])
def test_repair_download_is_verified_before_replacing_incomplete_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import huggingface_hub

    target = tmp_path / "bge_zh"
    target.mkdir()
    (target / "custom").write_bytes(b"keep")
    files = {"model.onnx": (2, hashlib.sha256(b"ok").hexdigest())}
    calls = []

    def download(repo: str, remote: str, *, revision: str, local_dir: Path) -> str:
        calls.append((repo, remote, revision))
        source = local_dir / remote
        source.parent.mkdir(exist_ok=True)
        source.write_bytes(b"no" if failure == "checksum" else b"ok")
        return str(source)

    rename = Path.rename

    def rename_directory(path: Path, dst: Path) -> Path:
        if failure == "rename" and dst == target and path.name == target.name:
            raise PermissionError("busy")
        return rename(path, dst)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)
    monkeypatch.setattr(Path, "rename", rename_directory)
    args = (target, "repo", "revision", files, "onnx/")
    with pytest.raises(FileNotFoundError):
        assets._install(*args)
    assert not calls
    if failure == "none":
        assets._install(*args, force=True)
        assets._install(*args, force=True)
        assert (target / "model.onnx").read_bytes() == b"ok"
        (old,) = tmp_path.glob("bge_zh.backup-*")
        assert (old / "custom").read_bytes() == b"keep"
    else:
        with pytest.raises(ValueError if failure == "checksum" else PermissionError):
            assets._install(*args, force=True)
        assert (target / "custom").read_bytes() == b"keep"
        assert not (target / "model.onnx").exists()
    assert calls == [("repo", "onnx/model.onnx", "revision")]


def test_force_refuses_regular_file_as_model_directory(tmp_path: Path) -> None:
    target = tmp_path / "ctc_zh"
    target.write_bytes(b"keep")
    with pytest.raises(ValueError, match="普通模型目录"):
        assets._install(target, "repo", "revision", {}, force=True)
    assert target.read_bytes() == b"keep"
