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
