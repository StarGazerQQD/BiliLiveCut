"""Engine Pack 与模型安装测试套件。

覆盖:
* Engine Pack Manifest 构建与校验
* CRC32 流式计算与十六进制格式
* 正确本地包路径 — CRC 成功 → 网络 0
* CRC32 错误路径 — CRC 失败 → 全量下载四模型
* 包缺失路径 — 本地不存在 → 全量下载四模型
* Zip Slip 防护
* 安装清单读写
* 原子安装与回滚
* 已安装模型跳过安装
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import zipfile
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pytest import MonkeyPatch

# 添加 portable 模块到路径 (与 test_portable.py 一致)
_portable_dir = Path(__file__).resolve().parent.parent  # portable/
_proj_root = _portable_dir.parent.parent  # BiliLiveCut/
_src_dir = _portable_dir / "src"  # portable/src/
sys.path.insert(0, str(_portable_dir))
sys.path.insert(0, str(_proj_root))
sys.path.insert(0, str(_src_dir))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from blc_portable.engine_pack.manifest import MANIFEST_FORMAT_VERSION  # noqa: E402
from blc_portable.payload.manifest import RELEASE_VERSION as _EP_RELEASE_VERSION  # noqa: E402
from engine_pack_helpers import current_tree_manifest, installed_manifest  # noqa: E402

# ── 测试辅助 ────────────────────────────────────────────────


@pytest.fixture
def tmp_app_root() -> Generator[Path, None, None]:
    """创建临时应用根目录。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "models").mkdir(exist_ok=True)
        (root / "runtime").mkdir(exist_ok=True)
        yield root


@pytest.fixture
def fixture_engine_pack(release_fixture_environment: None) -> Generator[Path, None, None]:
    """生成测试用 Fixture Engine Pack (小型占位文件)."""
    with tempfile.TemporaryDirectory() as pack_tmp:
        pack_dir = Path(pack_tmp)
        staging = pack_dir / "ep-staging"
        staging.mkdir(exist_ok=True)

        engines = ["qwen3_asr", "sensevoice", "funasr_nano"]
        for eng in engines:
            eng_dir = staging / "models" / eng
            eng_dir.mkdir(parents=True)
            (eng_dir / "model.bin").write_bytes(b"fixture-model-data-" + eng.encode() * 10)
            (eng_dir / "config.json").write_text('{"_fixture": true}', encoding="utf-8")

        manifest = current_tree_manifest(staging)
        (staging / "engine-pack-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # 打包 ZIP (单次)
        zip_path = pack_dir / "test.engine.pack.zip"

        # 先计算 SHA-256 (打包后)
        with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(staging.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(staging).as_posix())

        shutil.rmtree(str(staging))
        yield zip_path


@pytest.mark.parametrize("damage", ["missing", "size", "same_size"])
def test_explicit_pack_repairs_only_damaged_engine(
    tmp_path: Path,
    fixture_engine_pack: Path,
    damage: str,
) -> None:
    from blc_portable.engine_pack.installer import check_installed_models, install_from_engine_pack
    from blc_portable.launcher.model_downloader import provision_models
    from model_catalog import load_engines

    install_from_engine_pack(tmp_path, fixture_engine_pack, "", "", desired_engines=load_engines())
    weight = tmp_path / "models/funasr_nano/model.bin"
    original = weight.read_bytes()
    unchanged = tmp_path / "models/sensevoice/model.bin"
    old_mtime = unchanged.stat().st_mtime_ns
    if damage == "missing":
        weight.unlink()
    else:
        weight.write_bytes(b"x" * (len(original) if damage == "same_size" else 3))
    assert check_installed_models(tmp_path / "models")[0] == (damage == "same_size")
    result = provision_models(
        tmp_path,
        config_dir=_portable_dir / "config",
        expected_filename="unused.zip",
        expected_crc32="",
        expected_sha256="",
        user_engine_pack_path=str(fixture_engine_pack),
        offline=True,
        fallback_online=False,
    )
    assert result["installed_engines"] == ["funasr_nano"]
    assert weight.read_bytes() == original and unchanged.stat().st_mtime_ns == old_mtime
    assert check_installed_models(tmp_path / "models", full_rehash=True)[0]


@pytest.mark.parametrize("invalid", ["schema", "zip", "hash"])
@pytest.mark.parametrize("fallback,offline", [(True, False), (False, False), (True, True)])
def test_invalid_pack_fallback_respects_policy(
    tmp_path: Path,
    fixture_engine_pack: Path,
    monkeypatch: MonkeyPatch,
    invalid: str,
    fallback: bool,
    offline: bool,
) -> None:
    from blc_portable.launcher import model_downloader

    bad = tmp_path / "bad.zip"
    if invalid == "zip":
        bad.write_bytes(b"not a zip")
    elif invalid == "schema":
        _rewrite_pack_manifest(fixture_engine_pack, bad, lambda data: data.update(format_version=999))
    else:
        shutil.copyfile(fixture_engine_pack, bad)
    calls: list[Path] = []

    def online(app_root: Path, **kwargs: object) -> dict[str, str]:
        calls.append(app_root)
        return {"source": "online_boundary"}

    monkeypatch.setattr(model_downloader, "download_all_engines", online)
    options = dict(
        config_dir=_portable_dir / "config",
        expected_filename=bad.name,
        expected_crc32="BAD" if invalid == "hash" else "",
        expected_sha256="",
        user_engine_pack_path=str(bad),
        offline=offline,
        fallback_online=fallback,
    )
    if fallback and not offline:
        assert model_downloader.provision_models(tmp_path / "app", **options)["source"] == "online_boundary"
        assert len(calls) == 1
    else:
        with pytest.raises(RuntimeError):
            model_downloader.provision_models(tmp_path / "app", **options)
        assert not calls


@pytest.mark.parametrize("compression", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2])
def test_corrupt_compressed_pack_can_fallback_online(
    tmp_path: Path,
    fixture_engine_pack: Path,
    monkeypatch: MonkeyPatch,
    compression: int,
) -> None:
    import struct

    from blc_portable.launcher import model_downloader

    bad = tmp_path / "compressed.zip"
    with zipfile.ZipFile(fixture_engine_pack) as source, zipfile.ZipFile(bad, "w", compression=compression) as target:
        for member in source.infolist():
            target.writestr(member.filename, source.read(member))
    with zipfile.ZipFile(bad) as archive:
        info = archive.infolist()[0]
    content = bytearray(bad.read_bytes())
    name_len, extra_len = struct.unpack_from("<HH", content, info.header_offset + 26)
    offset = info.header_offset + 30 + name_len + extra_len
    content[offset : offset + info.compress_size] = b"\x00" * info.compress_size
    bad.write_bytes(content)
    monkeypatch.setattr(model_downloader, "download_all_engines", lambda *args, **kwargs: {"source": "online"})
    result = model_downloader.provision_models(
        tmp_path / "app",
        config_dir=_portable_dir / "config",
        expected_filename=bad.name,
        expected_crc32="",
        expected_sha256="",
        user_engine_pack_path=str(bad),
        offline=False,
        fallback_online=True,
    )
    assert result["source"] == "online"


def _rewrite_pack_manifest(source: Path, destination: Path, mutate: Any) -> Path:
    """Copy a fixture pack while mutating only release/identity metadata."""
    extracted = destination.parent / f"{destination.stem}-tree"
    with zipfile.ZipFile(source) as archive:
        archive.extractall(extracted)
    manifest_path = extracted / "engine-pack-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mutate(manifest)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(extracted.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(extracted).as_posix())
    return destination


class TestEnginePackConsole:
    """Engine Pack CLI 控制台兼容性回归测试。"""

    def test_main_reconfigures_legacy_console_before_output(self, monkeypatch: MonkeyPatch) -> None:
        """cp1252 重定向流不得因中文状态或错误信息崩溃。"""
        from blc_portable.engine_pack import builder

        stdout_bytes = io.BytesIO()
        stderr_bytes = io.BytesIO()
        stdout = io.TextIOWrapper(stdout_bytes, encoding="cp1252", errors="strict")
        stderr = io.TextIOWrapper(stderr_bytes, encoding="cp1252", errors="strict")

        monkeypatch.setattr(sys, "stdout", stdout)
        monkeypatch.setattr(sys, "stderr", stderr)
        monkeypatch.setattr(sys, "argv", ["build_engine_pack.py", "--fixture"])

        def fail_build_engine_pack(*, fixture: bool, from_cache: bool) -> dict[str, Any]:
            assert fixture is True
            assert from_cache is False
            print("Fixture 模式")
            raise RuntimeError("构建错误")

        monkeypatch.setattr(builder, "build_engine_pack", fail_build_engine_pack)

        assert builder.main() == 1
        stdout.flush()
        stderr.flush()

        assert stdout.encoding.lower().replace("_", "-") == "utf-8"
        assert stderr.encoding.lower().replace("_", "-") == "utf-8"
        output = stdout_bytes.getvalue().decode("utf-8")
        assert "Fixture 模式" in output
        assert "[错误] 构建错误" in output


# ── Manifest 测试 ────────────────────────────────────────────


class TestEnginePackManifest:
    """Engine Pack Manifest 数据结构与校验测试。"""

    def test_engines_definition(self) -> None:
        """目录仅发布所支持的三个权重组件。"""
        from model_catalog import load_engines

        ids = [engine.engine_id for engine in load_engines()]
        assert set(ids) == {"qwen3_asr", "sensevoice", "funasr_nano"}

    def test_nano_includes_its_tokenizer_component(self) -> None:
        from model_catalog import get_engine_by_id

        nano = get_engine_by_id("funasr_nano")
        assert nano is not None
        assert [component.target_subdir for component in nano.third_party_components] == ["Qwen3-0.6B"]

    def test_create_manifest(self) -> None:
        """create_manifest 生成有效的 Manifest。"""
        from blc_portable.engine_pack.manifest import SOURCE_COMMIT_FULL, create_manifest

        m = create_manifest(
            source_commit=SOURCE_COMMIT_FULL,
            builder_commit="b" * 40,
            file_list={},
            fixture=True,
        )

        assert m.format_version == MANIFEST_FORMAT_VERSION
        assert m.engine_pack_version == _EP_RELEASE_VERSION
        assert m.fixture is True
        assert len(m.engines) == 3
        assert m.get_engine_ids() == ["qwen3_asr", "sensevoice", "funasr_nano"]

    def test_validate_manifest_valid(self) -> None:
        """完整 Manifest 校验通过。"""
        from blc_portable.engine_pack.manifest import SOURCE_COMMIT_FULL, create_manifest, validate_manifest

        m = create_manifest(
            source_commit=SOURCE_COMMIT_FULL,
            builder_commit="b" * 40,
            file_list={},
            fixture=True,
        )
        errors = validate_manifest(m)
        assert errors == []

    def test_validate_manifest_missing_engine(self) -> None:
        """缺少引擎时校验报错。"""
        from blc_portable.engine_pack.manifest import (
            SOURCE_COMMIT_FULL,
            SOURCE_COMMIT_SHORT,
            EnginePackManifest,
            validate_manifest,
        )

        m = EnginePackManifest(
            format_version=MANIFEST_FORMAT_VERSION,
            engine_pack_version=_EP_RELEASE_VERSION,
            portable_release_version=_EP_RELEASE_VERSION,
            source_commit=SOURCE_COMMIT_FULL,
            source_commit_short=SOURCE_COMMIT_SHORT,
            builder_commit="b" * 40,
            fixture=True,
            engines=[],
            total_files=0,
            files={},
        )
        errors = validate_manifest(m)
        assert len(errors) > 0

    def test_legacy_archive_fields_are_rejected(self) -> None:
        """旧版内部归档哈希字段不得再被解析。"""
        from blc_portable.engine_pack.manifest import SOURCE_COMMIT_FULL, EnginePackManifest, create_manifest

        raw = create_manifest(
            source_commit=SOURCE_COMMIT_FULL,
            builder_commit="b" * 40,
            file_list={},
            fixture=True,
        ).to_dict()
        raw["archive_crc32"] = "1234ABCD"
        with pytest.raises(ValueError, match="未知字段"):
            EnginePackManifest.from_dict(raw)

    def test_get_engine_pack_info(self) -> None:
        """get_engine_pack_info 返回内置信息。"""
        from blc_portable.engine_pack.manifest import get_engine_pack_info

        info = get_engine_pack_info()
        assert "filename" in info
        assert "crc32" in info
        assert "expected_engine_ids" in info
        assert len(info["expected_engine_ids"]) == 3


# ── CRC32 测试 ────────────────────────────────────────────────


class TestCRC32:
    """CRC32 流式计算测试。"""

    def test_crc32_uppercase_hex(self, tmp_path: Path) -> None:
        """CRC32 输出应为 8 位大写十六进制。"""
        from blc_portable.engine_pack.installer import compute_crc32

        p = tmp_path / "test.bin"
        p.write_bytes(b"test")
        result = compute_crc32(p)
        assert len(result) == 8
        assert result == result.upper()
        assert all(c in "0123456789ABCDEF" for c in result)

    def test_crc32_empty_file(self, tmp_path: Path) -> None:
        """空文件 CRC32 应为 00000000。"""
        from blc_portable.engine_pack.installer import compute_crc32

        p = tmp_path / "empty.bin"
        p.write_bytes(b"")
        assert compute_crc32(p) == "00000000"


# ── Engine Pack 安装测试 ─────────────────────────────────────


class TestEnginePackInstall:
    """本地 Engine Pack 安装测试。"""

    def test_find_local_engine_packs(self, tmp_app_root: Path, fixture_engine_pack: Path) -> None:
        """在 app_root 下能找到 Engine Pack。"""
        from blc_portable.engine_pack.installer import find_local_engine_packs

        dest = tmp_app_root / fixture_engine_pack.name
        shutil.copy2(str(fixture_engine_pack), str(dest))

        result = find_local_engine_packs(tmp_app_root, fixture_engine_pack.name)
        assert [item.name for item in result] == [fixture_engine_pack.name]

    def test_find_local_not_found(self, tmp_app_root: Path) -> None:
        """找不到时应返回 None。"""
        from blc_portable.engine_pack.installer import find_local_engine_packs

        result = find_local_engine_packs(tmp_app_root, "nonexistent.zip")
        assert result == []

    def test_crc32_match_install(self, tmp_app_root: Path, fixture_engine_pack: Path) -> None:
        """CRC32 匹配时应成功安装，网络请求为 0。"""
        from blc_portable.engine_pack.installer import compute_crc32, compute_sha256, install_from_engine_pack

        dest = tmp_app_root / fixture_engine_pack.name
        shutil.copy2(str(fixture_engine_pack), str(dest))

        crc32_val = compute_crc32(dest)
        sha256_val = compute_sha256(dest)

        result = install_from_engine_pack(
            tmp_app_root,
            dest,
            expected_crc32=crc32_val,
            expected_sha256=sha256_val,
        )

        assert result["source"] == "engine_pack"
        assert result["network_requests"] == 0
        assert result["engines"] == ["funasr_nano"]

        models_dir = tmp_app_root / "models"
        assert not (models_dir / "qwen3_asr").exists()
        assert not (models_dir / "sensevoice").exists()
        assert (models_dir / "funasr_nano").exists()

        installed = models_dir / "engine-pack-installed.json"
        assert installed.exists()
        info = json.loads(installed.read_text(encoding="utf-8"))
        assert info["schema_version"] == 7
        assert len(info["model_set_fingerprint"]) == 64
        assert "engine_pack_version" not in info

    def test_user_supplied_pack_without_embedded_digests(self, tmp_app_root: Path, fixture_engine_pack: Path) -> None:
        """No-pack launchers accept local packs after complete internal-manifest verification."""
        from blc_portable.engine_pack.installer import install_from_engine_pack

        dest = tmp_app_root / fixture_engine_pack.name
        shutil.copy2(str(fixture_engine_pack), str(dest))

        result = install_from_engine_pack(
            tmp_app_root,
            dest,
            expected_crc32="",
            expected_sha256="",
        )

        assert result["source"] == "engine_pack"
        assert result["network_requests"] == 0

    def test_older_release_pack_is_accepted_only_when_content_matches(
        self,
        tmp_app_root: Path,
        fixture_engine_pack: Path,
        tmp_path: Path,
    ) -> None:
        """发行来源不参与模型内容身份，安装后仍逐文件复检。"""
        from blc_portable.engine_pack.installer import install_from_engine_pack

        old_pack = _rewrite_pack_manifest(
            fixture_engine_pack,
            tmp_path / "BiliLiveCut-EnginePack-0.1.17.4-alpha.zip",
            lambda manifest: manifest.update(
                {
                    "engine_pack_version": "0.1.17.4-alpha",
                    "portable_release_version": "0.1.17.4-alpha",
                }
            ),
        )

        result = install_from_engine_pack(tmp_app_root, old_pack, "", "")
        assert result["network_requests"] == 0
        assert result["installed_engines"] == ["funasr_nano"]
        from blc_portable.engine_pack.installer import check_installed_models

        assert check_installed_models(tmp_app_root / "models", full_rehash=True) == (True, [])

    def test_second_install_only_replaces_stale_engine(
        self,
        tmp_app_root: Path,
        fixture_engine_pack: Path,
    ) -> None:
        """Valid engines remain untouched when one fingerprint is stale."""
        from blc_portable.engine_pack.installer import install_from_engine_pack
        from model_catalog import load_engines

        install_from_engine_pack(tmp_app_root, fixture_engine_pack, "", "", desired_engines=load_engines())
        installed_path = tmp_app_root / "models" / "engine-pack-installed.json"
        installed = json.loads(installed_path.read_text(encoding="utf-8"))
        installed["engines"]["funasr_nano"]["content_fingerprint"] = "0" * 64
        installed_path.write_text(json.dumps(installed), encoding="utf-8")

        result = install_from_engine_pack(tmp_app_root, fixture_engine_pack, "", "")

        assert result["installed_engines"] == ["funasr_nano"]
        assert set(result["reused_engines"]) == {"qwen3_asr", "sensevoice"}

    def test_pack_with_changed_model_revision_is_rejected(
        self,
        tmp_app_root: Path,
        fixture_engine_pack: Path,
        tmp_path: Path,
    ) -> None:
        """Release-independent reuse still rejects a changed upstream snapshot."""
        from blc_portable.engine_pack.installer import install_from_engine_pack

        incompatible = _rewrite_pack_manifest(
            fixture_engine_pack,
            tmp_path / "incompatible.zip",
            lambda manifest: next(e for e in manifest["engines"] if e["engine_id"] == "funasr_nano").update(
                {"revision": "f" * 40}
            ),
        )

        with pytest.raises(RuntimeError, match="content fingerprint mismatch: funasr_nano"):
            install_from_engine_pack(tmp_app_root, incompatible, "", "")

    def test_crc32_mismatch_raises(self, tmp_app_root: Path, fixture_engine_pack: Path) -> None:
        """CRC32 不匹配时应抛出 RuntimeError。"""
        from blc_portable.engine_pack.installer import compute_sha256, install_from_engine_pack

        dest = tmp_app_root / fixture_engine_pack.name
        shutil.copy2(str(fixture_engine_pack), str(dest))
        sha256_val = compute_sha256(dest)

        with pytest.raises(RuntimeError, match="CRC32 mismatch"):
            install_from_engine_pack(
                tmp_app_root,
                dest,
                expected_crc32="DEADBEEF",
                expected_sha256=sha256_val,
            )

    def test_bad_crc32_does_not_install_models(self, tmp_app_root: Path, fixture_engine_pack: Path) -> None:
        """CRC32 失败时不应安装任何模型。"""
        from blc_portable.engine_pack.installer import compute_sha256, install_from_engine_pack

        dest = tmp_app_root / fixture_engine_pack.name
        shutil.copy2(str(fixture_engine_pack), str(dest))
        sha256_val = compute_sha256(dest)

        try:
            install_from_engine_pack(
                tmp_app_root,
                dest,
                expected_crc32="DEADBEEF",
                expected_sha256=sha256_val,
            )
        except RuntimeError:
            pass

        models_dir = tmp_app_root / "models"
        assert not (models_dir / "funasr_nano" / "model.bin").exists()


# ── 已安装模型检测 ───────────────────────────────────────────


class TestCheckInstalledModels:
    """已安装模型检测测试。"""

    def test_not_installed(self, tmp_app_root: Path) -> None:
        """未安装时返回 False。"""
        from blc_portable.engine_pack.installer import check_installed_models

        ok, _ = check_installed_models(tmp_app_root / "models")
        assert not ok

    @pytest.mark.parametrize(
        "field,value",
        [
            ("release_version", "0.1.18.4-alpha"),
            ("source_commit", "0" * 40),
            ("release_version", None),
            ("source_commit", "g" * 40),
        ],
    )
    def test_provenance_accepts_old_release_but_rejects_missing_or_invalid_identity(
        self, tmp_app_root: Path, field: str, value: str | None
    ) -> None:
        """合法旧来源复用相同内容，缺失或非法来源仍被拒绝。"""
        from blc_portable.engine_pack.installer import check_installed_models

        models_dir = tmp_app_root / "models"
        for eng in ["qwen3_asr", "sensevoice", "funasr_nano"]:
            (models_dir / eng).mkdir(exist_ok=True)
            (models_dir / eng / "model.bin").write_bytes(b"test")

        manifest = installed_manifest(models_dir)
        (models_dir / "engine-pack-installed.json").write_text(json.dumps(manifest), encoding="utf-8")

        if value is None:
            manifest.pop(field)
        else:
            manifest[field] = value
        (models_dir / "engine-pack-installed.json").write_text(json.dumps(manifest), encoding="utf-8")
        ok1, errors = check_installed_models(models_dir)
        if value is None or value == "g" * 40:
            assert not ok1 and errors
        else:
            assert ok1 and not errors

    def test_installed_and_valid(self, tmp_app_root: Path) -> None:
        """正确安装时返回 True。"""
        from blc_portable.engine_pack.installer import check_installed_models

        models_dir = tmp_app_root / "models"
        for eng in ["qwen3_asr", "sensevoice", "funasr_nano"]:
            (models_dir / eng).mkdir(exist_ok=True)
            (models_dir / eng / "model.bin").write_bytes(b"test")

        manifest = installed_manifest(models_dir)
        (models_dir / "engine-pack-installed.json").write_text(json.dumps(manifest), encoding="utf-8")

        ok2, _ = check_installed_models(models_dir)
        assert ok2


# ── Zip Slip 防护 ─────────────────────────────────────────────


class TestZipSlip:
    """安全解压测试。"""

    def test_reject_absolute_path(self, tmp_path: Path) -> None:
        """包含绝对路径的 ZIP 应被拒绝。"""
        from blc_portable.engine_pack.installer import _safe_extract

        zip_path = tmp_path / "bad.zip"
        target = tmp_path / "out"
        target.mkdir(exist_ok=True)

        with zipfile.ZipFile(str(zip_path), "w") as zf:
            zf.writestr("/etc/passwd", "bad")

        with pytest.raises(RuntimeError, match="绝对路径"):
            _safe_extract(zip_path, target)

    def test_reject_parent_traversal(self, tmp_path: Path) -> None:
        """包含 .. 的 ZIP 应被拒绝。"""
        from blc_portable.engine_pack.installer import _safe_extract

        zip_path = tmp_path / "bad.zip"
        target = tmp_path / "out"
        target.mkdir(exist_ok=True)

        with zipfile.ZipFile(str(zip_path), "w") as zf:
            zf.writestr("../escape.txt", "bad")

        with pytest.raises(RuntimeError, match=r"\.\."):
            _safe_extract(zip_path, target)


# ── 哈希函数测试 ──────────────────────────────────────────────


class TestHashFunctions:
    """哈希函数测试。"""

    def test_sha256_known_value(self, tmp_path: Path) -> None:
        """SHA-256 已知值测试。"""
        from blc_portable.engine_pack.installer import compute_sha256

        p = tmp_path / "test.bin"
        p.write_bytes(b"hello")
        expected = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
        assert compute_sha256(p) == expected

    def test_crc32_known_value(self, tmp_path: Path) -> None:
        """CRC32 已知值 (123456789)。"""
        from blc_portable.engine_pack.installer import compute_crc32

        p = tmp_path / "crc32_test.bin"
        p.write_bytes(b"123456789")
        result = compute_crc32(p)
        assert result == "CBF43926"
