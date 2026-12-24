"""Portable 构建系统完整测试套件。

覆盖:
- Source Snapshot (固定发布基线解析/提取/严格校验)
- Payload (构建/ZIP/Manifest/可复现性)
- Runtime 安装 (原子安装/staging/current.json)
- 用户数据保护 (.env/数据库/storage)
- Zip Slip 安全
"""

from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pytest import MonkeyPatch

# 添加 portable 模块到路径
_portable_dir = Path(__file__).resolve().parent.parent  # portable/
_proj_root = _portable_dir.parent.parent  # BiliLiveCut/
_src_dir = _portable_dir / "src"  # portable/src/

sys.path.insert(0, str(_src_dir))
sys.path.insert(0, str(_portable_dir))
sys.path.insert(0, str(_proj_root))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from payload_helpers import manifest_for_zip  # noqa: E402

# ── 辅助 ──────────────────────────────────────────────────────────


@pytest.fixture
def portable_dir() -> Path:
    """返回 portable 工具目录。"""
    return _portable_dir


@pytest.fixture
def tmp_worktree() -> str:
    """创建临时工作目录。"""
    with tempfile.TemporaryDirectory() as td:
        yield td


@pytest.fixture
def payload_zip() -> Path:
    """返回已构建的 Payload ZIP 路径。"""
    p = _portable_dir / "dist" / "payload" / "source_payload.zip"
    if not p.exists():
        pytest.skip("Payload ZIP 未构建，请先运行 build_payload.py")
    return p


@pytest.fixture
def payload_manifest() -> dict:
    """根据现有 ZIP 生成当前 schema 的测试 Manifest。"""
    path = _portable_dir / "dist" / "payload" / "source_payload.zip"
    if not path.exists():
        pytest.skip("Payload ZIP 未构建")
    return manifest_for_zip(path)


# ── Source Snapshot 测试 ──────────────────────────────────────────


class TestSourceSnapshot:
    """测试源码快照提取。"""

    def test_commit_resolvable(self) -> None:
        """验证当前 Portable 源码基线可解析。"""
        from blc_portable.payload.manifest import SOURCE_COMMIT_FULL, SOURCE_COMMIT_SHORT
        from blc_portable.payload.source_snapshot import resolve_commit

        full = resolve_commit(SOURCE_COMMIT_SHORT)
        assert len(full) == 40
        assert full == SOURCE_COMMIT_FULL

    def test_git_operations_are_independent_of_current_directory(
        self,
        tmp_path: Path,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """验证源码提取和来源校验不依赖调用者的当前工作目录。"""
        from blc_portable.payload.manifest import SOURCE_COMMIT_FULL
        from blc_portable.payload.source_snapshot import extract_source, verify_source_origin

        staging = tmp_path / "staging"
        staging.mkdir()
        monkeypatch.chdir(tmp_path)

        report = extract_source(SOURCE_COMMIT_FULL, staging)
        verify_source_origin(staging, SOURCE_COMMIT_FULL)
        actual = sorted(path.relative_to(staging).as_posix() for path in staging.rglob("*") if path.is_file())
        assert report["files"] == actual
        assert report["file_count"] == len(actual)

        assert report["source_commit_full"] == SOURCE_COMMIT_FULL

    def test_extract_contains_app_cli(self, tmp_worktree: str) -> None:
        """验证提取内容包含关键业务文件。"""
        from blc_portable.payload.manifest import SOURCE_COMMIT_FULL, SOURCE_COMMIT_SHORT
        from blc_portable.payload.source_snapshot import extract_source

        staging = Path(tmp_worktree) / "test_staging"
        staging.mkdir(parents=True)
        report = extract_source(SOURCE_COMMIT_FULL, staging)
        assert report["source_commit_short"] == SOURCE_COMMIT_SHORT
        assert (staging / "app" / "cli.py").exists()
        assert (staging / "pyproject.toml").exists()

    def test_extract_no_workspace_contamination(self, tmp_worktree: str) -> None:
        """验证提取内容不包含当前工作区的脏文件。"""
        from blc_portable.payload.manifest import SOURCE_COMMIT_FULL
        from blc_portable.payload.source_snapshot import extract_source

        staging = Path(tmp_worktree) / "test_clean"
        staging.mkdir(parents=True)
        extract_source(SOURCE_COMMIT_FULL, staging)

        # 确认不包含构建产物
        assert not (staging / ".venv").exists()
        assert not (staging / "build").exists()
        assert not (staging / "dist").exists()

    def test_source_origin_rejects_business_file_tampering(self, tmp_worktree: str) -> None:
        """验证关键业务文件偏离固定 Commit 时构建失败。"""
        from blc_portable.payload.manifest import SOURCE_COMMIT_FULL
        from blc_portable.payload.source_snapshot import extract_source, verify_source_origin

        staging = Path(tmp_worktree) / "test_tamper"
        staging.mkdir(parents=True)
        extract_source(SOURCE_COMMIT_FULL, staging)
        backends = staging / "app" / "analysis" / "transcription" / "backends.py"
        backends.write_text(backends.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")

        with pytest.raises(RuntimeError, match="backends.py.*不一致"):
            verify_source_origin(staging, SOURCE_COMMIT_FULL)

    def test_workspace_baseline_rejects_business_source_drift(self, monkeypatch: MonkeyPatch) -> None:
        """固定基线不得静默漏掉当前业务源码修复。"""
        from blc_portable.payload import source_snapshot

        outputs = iter(["app/cli.py\n", ""])

        def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(returncode=0, stdout=next(outputs), stderr="")

        monkeypatch.setattr(source_snapshot.subprocess, "run", fake_run)

        with pytest.raises(RuntimeError, match="app/cli.py.*从该提交构建"):
            source_snapshot.verify_workspace_source_baseline("a" * 40)

    def test_workspace_baseline_rejects_release_metadata_drift(self, monkeypatch: MonkeyPatch) -> None:
        """发布元数据也必须已经提交到固定源码基线。"""
        from blc_portable.payload import source_snapshot

        outputs = iter(["pyproject.toml\nsetup.py\n", ""])

        def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(returncode=0, stdout=next(outputs), stderr="")

        monkeypatch.setattr(source_snapshot.subprocess, "run", fake_run)

        with pytest.raises(RuntimeError, match="pyproject.toml.*从该提交构建"):
            source_snapshot.verify_workspace_source_baseline("a" * 40)


# ── Payload 测试 ──────────────────────────────────────────────────


class TestPayload:
    """测试 Payload 构建和校验。"""

    def test_payload_zip_exists(self, payload_zip: Path) -> None:
        """验证 Payload ZIP 存在且非空。"""
        assert payload_zip.exists()
        assert payload_zip.stat().st_size > 0

    def test_manifest_valid(self, payload_manifest: dict, payload_zip: Path) -> None:
        """验证 Manifest 基本字段。"""
        from blc_portable.payload.manifest import (
            MANIFEST_FORMAT_VERSION,
            RELEASE_VERSION,
            SOURCE_COMMIT_FULL,
            SOURCE_COMMIT_SHORT,
            validate_manifest,
        )

        assert payload_manifest["portable_release_version"] == RELEASE_VERSION
        assert payload_manifest["core_source_commit"] == SOURCE_COMMIT_FULL
        assert payload_manifest["core_source_commit_short"] == SOURCE_COMMIT_SHORT
        assert payload_manifest["format_version"] == MANIFEST_FORMAT_VERSION
        assert "payload_sha256" in payload_manifest
        assert len(payload_manifest["payload_sha256"]) == 64
        assert "files" in payload_manifest
        assert payload_manifest["file_count"] == len(payload_manifest["files"])

        errors = validate_manifest(payload_manifest, payload_zip)
        assert not errors, f"Manifest validation errors: {errors}"

    def test_payload_sha256_matches(self, payload_manifest: dict, payload_zip: Path) -> None:
        """验证 Payload ZIP SHA-256 与 Manifest 一致。"""
        from blc_portable.payload.manifest import compute_payload_sha256

        actual = compute_payload_sha256(payload_zip)
        expected = payload_manifest["payload_sha256"]
        assert actual == expected

    def test_payload_contains_canonical_project_license(self, payload_manifest: dict, payload_zip: Path) -> None:
        """Payload 必须携带与仓库根目录完全一致的项目 LICENSE。"""
        import hashlib
        import zipfile

        expected = (_portable_dir.parent.parent / "LICENSE").read_bytes()
        with zipfile.ZipFile(payload_zip) as zf:
            assert zf.read("LICENSE") == expected
        assert payload_manifest["project_license"] == "MIT"
        assert payload_manifest["project_license_sha256"] == hashlib.sha256(expected).hexdigest()

    def test_payload_no_sensitive_files(self) -> None:
        """验证 Payload 不包含敏感文件。"""
        import zipfile

        zip_path = _portable_dir / "dist" / "payload" / "source_payload.zip"
        if not zip_path.exists():
            pytest.skip("Payload not built")

        forbidden_paths = [".git/", "storage/", ".db"]
        forbidden_names = [".env"]  # 仅文件名，不含 .env.example
        with zipfile.ZipFile(zip_path) as zf:
            entries = zf.namelist()
            assert ".env.example" in entries, "Payload 缺少 Full 首次运行所需的 .env.example"
            for entry in entries:
                lower = entry.lower()
                for bad in forbidden_paths:
                    assert bad not in lower, f"Payload 包含禁止文件: {entry}"
                name = entry.rsplit("/", 1)[-1]
                if name in forbidden_names:
                    raise AssertionError(f"Payload 包含禁止文件: {entry}")

    def test_payload_env_template_drives_full_first_run(self, tmp_path: Path) -> None:
        """Payload 必须保留模板，并让 Full 首次运行生成根目录 .env。"""
        from blc_portable.launcher.main import ensure_env
        from blc_portable.payload.builder import _collect_included_files, _safe_extract_zip, _write_zip

        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        template_content = "APP_ENV=portable-test\n"
        (staging_dir / ".env.example").write_text(template_content, encoding="utf-8")
        (staging_dir / ".env").write_text("SECRET=must-not-ship\n", encoding="utf-8")

        included_files = _collect_included_files(staging_dir)
        assert ".env.example" in included_files
        assert ".env" not in included_files

        payload_zip = tmp_path / "source_payload.zip"
        source_dir = tmp_path / "release"
        app_root = tmp_path / "portable-full"
        app_root.mkdir()
        _write_zip(payload_zip, staging_dir, included_files)
        _safe_extract_zip(payload_zip, source_dir)

        ensure_env(app_root, source_dir)

        assert (app_root / ".env").read_text(encoding="utf-8") == template_content

    def test_manual_and_generated_env_use_valid_defaults(self, tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
        from blc_portable.launcher.main import ensure_env
        from dotenv import dotenv_values

        from app.core.config import Settings

        monkeypatch.chdir(tmp_path)
        ensure_env(tmp_path, _proj_root)
        manual = _portable_dir / "config" / "env.example"
        generated = tmp_path / ".env"
        defaults = dotenv_values(manual)
        assert {"STORAGE_ROOT", "DATABASE_URL", "FFMPEG_PATH", "FFPROBE_PATH"} <= defaults.keys()
        assert defaults.items() <= dotenv_values(generated).items()
        for path in (manual, generated):
            Settings(_env_file=path)

    def test_portable_env_omits_launcher_only_pip_settings(self, tmp_path: Path) -> None:
        """Launcher 的 pip 镜像配置不得进入应用严格校验的 .env。"""
        from blc_portable.launcher.main import ensure_env

        source_dir = tmp_path / "release"
        source_dir.mkdir()
        (source_dir / ".env.example").write_text(
            "APP_ENV=dev\n"
            "PIP_INDEX_URL=https://example.invalid/simple/\n"
            "PIP_EXTRA_INDEX_URL=https://backup.invalid/simple/\n"
            "STORAGE_ROOT=./storage\n",
            encoding="utf-8",
        )
        app_root = tmp_path / "portable"
        app_root.mkdir()

        ensure_env(app_root, source_dir)

        generated = (app_root / ".env").read_text(encoding="utf-8")
        assert "APP_ENV=dev" in generated
        assert "STORAGE_ROOT=./storage" in generated
        assert "PIP_INDEX_URL=" not in generated
        assert "PIP_EXTRA_INDEX_URL=" not in generated

    def test_full_first_run_rejects_payload_without_env_template(self, tmp_path: Path) -> None:
        """模板缺失时必须明确失败，禁止静默跳过配置初始化。"""
        from blc_portable.launcher.main import ensure_env

        app_root = tmp_path / "portable-full"
        source_dir = tmp_path / "release"
        app_root.mkdir()
        source_dir.mkdir()

        with pytest.raises(FileNotFoundError, match=r"\.env\.example"):
            ensure_env(app_root, source_dir)

    def test_payload_reproducible(self, tmp_path: Path) -> None:
        """同一内容的文件时间变化不影响制品，正文变化必须影响制品。"""
        import os

        from blc_portable.payload.builder import _write_zip

        source = tmp_path / "example.txt"
        source.write_bytes(b"payload")
        first = tmp_path / "first.zip"
        second = tmp_path / "second.zip"
        _write_zip(first, tmp_path, [source.name])
        os.utime(source, (1000000000, 1000000000))
        _write_zip(second, tmp_path, [source.name])
        assert first.read_bytes() == second.read_bytes()
        source.write_bytes(b"updated")
        _write_zip(second, tmp_path, [source.name])
        assert first.read_bytes() != second.read_bytes()

    def test_zip_slip_defense(self) -> None:
        """验证 Zip Slip 防护。"""
        import zipfile

        from blc_portable.payload.builder import _safe_extract_zip

        # 创建一个包含路径遍历的 ZIP
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            evil_zip = tmp / "evil.zip"
            with zipfile.ZipFile(str(evil_zip), "w") as zf:
                # 绝对路径
                zf.writestr("/etc/passwd", "evil")
            with pytest.raises(RuntimeError, match="绝对路径"):
                _safe_extract_zip(evil_zip, tmp / "out")

            evil_zip.unlink()
            with zipfile.ZipFile(str(evil_zip), "w") as zf:
                # 路径遍历
                zf.writestr("../escape.txt", "evil")
            with pytest.raises(RuntimeError, match="路径遍历"):
                _safe_extract_zip(evil_zip, tmp / "out")

            evil_zip.unlink()
            with zipfile.ZipFile(str(evil_zip), "w") as zf:
                # 盘符
                zf.writestr("C:\\\\windows\\\\system.ini", "evil")
            with pytest.raises(RuntimeError, match="盘符"):
                _safe_extract_zip(evil_zip, tmp / "out")


# ── Runtime 安装测试 ─────────────────────────────────────────────


class TestRuntimeInstall:
    """测试 Runtime 原子安装。"""

    def test_launcher_installs_pinned_source_from_embedded_payload(
        self, tmp_path: Path, monkeypatch: MonkeyPatch
    ) -> None:
        from blc_portable.launcher.main import install_source_from_payload
        from blc_portable.runtime.activation import read_current_json

        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "LICENSE").write_bytes((_proj_root / "LICENSE").read_bytes())
        payload = bundle / "source_payload.zip"
        with zipfile.ZipFile(payload, "w") as archive:
            for filename in ("LICENSE", "app/cli.py", "pyproject.toml"):
                archive.write(_proj_root / filename, filename)
        manifest = manifest_for_zip(payload)
        builder = "a" * 40
        manifest["builder_commit"] = builder
        manifest_path = bundle / "payload_manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)

        app_root = tmp_path / "install"
        release = install_source_from_payload(app_root)
        current = read_current_json(app_root)
        assert current is not None
        assert current["release_id"] == release.name
        assert current["source_commit"] == manifest["core_source_commit"]
        assert current["source_commit_short"] == manifest["core_source_commit_short"]
        assert current["builder_commit"] == builder
        assert (release / "app" / "cli.py").is_file()

        manifest.update(core_source_commit=builder, core_source_commit_short=builder[:7])
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(RuntimeError, match="core_source_commit"):
            install_source_from_payload(app_root)
        assert read_current_json(app_root) == current

    @staticmethod
    def _install(app_root: Path, payload_zip: Path, payload_manifest: dict) -> Path:
        from blc_portable.payload.manifest import RELEASE_VERSION, SOURCE_COMMIT_SHORT
        from blc_portable.runtime.installer import install_from_payload

        return install_from_payload(
            app_root,
            payload_zip,
            payload_manifest,
            expected_hash=str(payload_manifest["payload_sha256"]),
            expected_version=RELEASE_VERSION,
            expected_commit=SOURCE_COMMIT_SHORT,
        )

    def test_install_release(self, payload_zip: Path, payload_manifest: dict, tmp_worktree: str) -> None:
        """测试首次安装。"""
        app_root = Path(tmp_worktree)
        release_dir = self._install(app_root, payload_zip, payload_manifest)
        assert release_dir.exists()
        assert (release_dir / "app" / "cli.py").exists()

    def test_install_skips_existing(self, payload_zip: Path, payload_manifest: dict, tmp_worktree: str) -> None:
        """测试相同 Release 不重复安装。"""
        app_root = Path(tmp_worktree)
        first = self._install(app_root, payload_zip, payload_manifest)
        second = self._install(app_root, payload_zip, payload_manifest)
        assert first == second
        assert second.exists()

    def test_current_json_atomic(self, payload_zip: Path, payload_manifest: dict, tmp_worktree: str) -> None:
        """测试 current.json 原子写入。"""
        from blc_portable.payload.manifest import RELEASE_VERSION, SOURCE_COMMIT_SHORT
        from blc_portable.runtime.activation import read_current_json

        app_root = Path(tmp_worktree)
        self._install(app_root, payload_zip, payload_manifest)

        current = read_current_json(app_root)
        assert current is not None
        assert current["release_version"] == RELEASE_VERSION
        assert current["source_commit_short"] == SOURCE_COMMIT_SHORT
        assert "payload_sha256" in current

    def test_staging_not_left_behind(self, payload_zip: Path, payload_manifest: dict, tmp_worktree: str) -> None:
        """测试 staging 目录在安装后清理。"""
        from blc_portable.runtime import get_runtime_dir

        app_root = Path(tmp_worktree)
        self._install(app_root, payload_zip, payload_manifest)

        assert not list(get_runtime_dir(app_root).glob("staging-*"))


# ── 用户数据保护测试 ──────────────────────────────────────────────


class TestUserDataProtection:
    """测试用户数据隔离。"""

    def test_env_not_overwritten(self, tmp_worktree: str) -> None:
        """测试已有 .env 不被覆盖。"""
        from blc_portable.launcher.main import ensure_env

        # 先安装 Release
        app_root = Path(tmp_worktree)
        payload_zip = _portable_dir / "dist" / "payload" / "source_payload.zip"
        if not payload_zip.exists():
            pytest.skip("Payload not built")
        manifest = manifest_for_zip(payload_zip)
        release_dir = TestRuntimeInstall._install(app_root, payload_zip, manifest)

        # 创建自定义 .env
        env_path = app_root / ".env"
        env_path.write_text("MY_CUSTOM_KEY=hello", encoding="utf-8")

        ensure_env(app_root, release_dir)

        # 验证内容不变
        content = env_path.read_text(encoding="utf-8")
        assert "MY_CUSTOM_KEY=hello" in content

    def test_release_dir_not_containing_data(self, tmp_worktree: str) -> None:
        """测试 Release 目录不包含数据库/storage。"""
        payload_zip = _portable_dir / "dist" / "payload" / "source_payload.zip"
        if not payload_zip.exists():
            pytest.skip("Payload not built")

        import zipfile

        with zipfile.ZipFile(payload_zip) as zf:
            entries = zf.namelist()
            for e in entries:
                assert "storage/" not in e
                assert ".db" not in e
                # .env.example 允许，但 .env 本身禁止
                name = e.rsplit("/", 1)[-1]
                assert name != ".env", f"Payload 包含 .env 文件: {e}"


# ── Manifest 篡改检测测试 ───────────────────────────────────────


class TestManifestTamperDetection:
    """测试 Payload/Manifest 篡改检测。"""

    def test_manifest_tamper_detected(self, payload_zip: Path, payload_manifest: dict, tmp_worktree: str) -> None:
        """测试 Manifest 篡改被检测。"""
        app_root = Path(tmp_worktree)
        tampered = dict(payload_manifest)
        tampered["payload_sha256"] = "0" * 64

        with pytest.raises(RuntimeError, match="Manifest|Payload"):
            TestRuntimeInstall._install(app_root, payload_zip, tampered)

    def test_payload_tamper_detected(self, payload_manifest: dict, tmp_worktree: str) -> None:
        """测试 Payload ZIP 篡改被检测。"""
        app_root = Path(tmp_worktree)
        # 创建一个假 ZIP
        fake_zip = Path(tmp_worktree) / "fake.zip"
        fake_zip.write_text("not a real payload")

        with pytest.raises(RuntimeError):
            TestRuntimeInstall._install(app_root, fake_zip, payload_manifest)


# ── 资源路径测试 ──────────────────────────────────────────────────


class TestBundleResourcePath:
    """测试 get_bundled_resource_path。"""

    def test_not_frozen_finds_payload(self) -> None:
        """测试非 PyInstaller 环境下能找到 Payload。"""
        assert not getattr(sys, "frozen", False)
        # CI 环境不构建 Payload，跳过
        payload_dir = _portable_dir / "dist" / "payload"
        if not (payload_dir / "payload_manifest.json").exists():
            pytest.skip("payload not built (e.g. CI environment)")
        # 需要在 path 中有 launcher 模块
        sys.path.insert(0, str(_portable_dir))
        from blc_portable.launcher.main import get_bundled_resource_path

        p = get_bundled_resource_path("payload_manifest.json")
        assert p is not None
        assert p.exists()
