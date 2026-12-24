"""构建器测试 — Lite/Full EXE 构建约束。"""

from __future__ import annotations

import hashlib
import json
import runpy
import sys
import zipfile
from pathlib import Path

import pytest

_portable_dir = Path(__file__).resolve().parent.parent  # portable/
if str(_portable_dir / "src") not in sys.path:
    sys.path.insert(0, str(_portable_dir / "src"))


class TestLiteBuilder:
    def test_lite_has_release_version(self) -> None:
        from blc_portable.builders.lite import RELEASE_VERSION, build_exe  # noqa: E402
        from version_loader import get_version

        assert RELEASE_VERSION == get_version()
        assert callable(build_exe)

    def test_lite_rejects_everything_empty(self) -> None:
        from blc_portable.builders.lite import check_engine_pack_info  # noqa: E402

        info_path = _portable_dir / "resources" / "engine_pack_info.json"
        if info_path.exists():
            # Current engine_pack_info.json is a Fixture (4KB < 500MB)
            with pytest.raises(RuntimeError, match="too small"):
                check_engine_pack_info()
        else:
            with pytest.raises(RuntimeError):
                check_engine_pack_info()

    def test_lite_fixture_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from blc_portable.builders.lite import check_engine_pack_info  # noqa: E402

        monkeypatch.setenv("BLC_FIXTURE_BUILD", "1")
        # Should not raise
        check_engine_pack_info()

    def test_lite_rejects_stale_model_lock_hash(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """生产元数据不得继续引用旧模型锁摘要。"""
        from blc_portable.builders import lite

        resources_dir = tmp_path / "resources"
        config_dir = tmp_path / "config"
        resources_dir.mkdir()
        config_dir.mkdir()
        (config_dir / "model_sources.lock.json").write_bytes(b'{"current": true}\n')
        (resources_dir / "engine_pack_info.json").write_text(
            json.dumps(
                {
                    "format_version": 5,
                    "artifact_class": "production",
                    "engine_pack_version": lite.RELEASE_VERSION,
                    "portable_release_version": lite.RELEASE_VERSION,
                    "engine_pack_api_version": 5,
                    "model_set_version": 5,
                    "filename": f"BiliLiveCut-EnginePack-{lite.RELEASE_VERSION}.zip",
                    "size_bytes": 500_000_000,
                    "crc32": "1234ABCD",
                    "sha256": "a" * 64,
                    "content_manifest_sha256": "b" * 64,
                    "model_lock_sha256": "c" * 64,
                    "source_commit": "d" * 40,
                    "builder_commit": "e" * 40,
                    "build_timestamp": "2026-08-12T00:00:00",
                    "expected_engine_ids": ["whisper", "paraformer", "sensevoice", "funasr_nano"],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(lite, "PORTABLE_DIR", tmp_path)

        with pytest.raises(RuntimeError, match="model_lock_sha256 mismatch"):
            lite.check_engine_pack_info()

    def test_official_release_mode_is_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The no-pack release mode must be selected by an explicit CLI flag."""
        from blc_portable.builders import lite

        calls: list[bool] = []

        def fake_build_exe(*, without_engine_pack: bool = False) -> Path:
            calls.append(without_engine_pack)
            return Path("BiliLiveCut.exe")

        monkeypatch.setattr(lite, "build_exe", fake_build_exe)
        assert lite.main(["--without-engine-pack"]) == 0
        assert calls == [True]

    def test_lite_documented_commands_match_supported_modes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Lite usage documentation must not advertise rejected CLI flags."""
        from blc_portable.builders import lite

        calls: list[bool] = []

        def fake_build_exe(*, without_engine_pack: bool = False) -> Path:
            calls.append(without_engine_pack)
            return Path("BiliLiveCut.exe")

        monkeypatch.setattr(lite, "build_exe", fake_build_exe)
        documentation = lite.__doc__ or ""

        assert "--skip-payload" not in documentation
        assert "--without-engine-pack" in documentation
        assert lite.main([]) == 0
        assert lite.main(["--without-engine-pack"]) == 0
        assert calls == [False, True]

    def test_lite_version_in_manifest(self) -> None:
        from blc_portable.builders.lite import RELEASE_VERSION as LITE_VERSION  # noqa: E402
        from blc_portable.payload.manifest import RELEASE_VERSION as MANIFEST_VERSION  # noqa: E402

        assert LITE_VERSION == MANIFEST_VERSION

    def test_lite_bootstrap_wheels_are_hash_verified(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from blc_portable.builders import lite

        wheel = tmp_path / "fixture-1.0-py3-none-any.whl"
        wheel.write_bytes(b"audited wheel")
        config = tmp_path / "bootstrap-wheels.json"
        config.write_text(
            json.dumps(
                [
                    {
                        "wheel_filename": wheel.name,
                        "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                    }
                ]
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(lite, "BOOTSTRAP_WHEELS_CONFIG", config)

        lite.check_bootstrap_wheels(tmp_path)
        wheel.write_bytes(b"tampered")
        with pytest.raises(RuntimeError, match="hash mismatch"):
            lite.check_bootstrap_wheels(tmp_path)

    def test_pyinstaller_spec_embeds_bootstrap_wheels(self) -> None:
        spec = (_portable_dir / "specs" / "portable_launcher.spec").read_text(encoding="utf-8")

        assert '"bootstrap-wheels"' in spec
        assert "Lite bootstrap wheels are missing" in spec

    def test_pyinstaller_spec_embeds_project_license(self) -> None:
        """Lite EXE 必须内嵌仓库根目录的项目 LICENSE。"""
        spec = (_portable_dir / "specs" / "portable_launcher.spec").read_text(encoding="utf-8")

        assert '_project_license = _here.parent.parent / "LICENSE"' in spec
        assert '(str(_project_license), ".")' in spec

    def test_project_license_is_canonical_and_hashable(self) -> None:
        """Portable 构建器只接受带指定版权人的规范 MIT License。"""
        from blc_portable.project_license import PROJECT_LICENSE_ID, PROJECT_LICENSE_PATH, project_license_sha256

        assert PROJECT_LICENSE_ID == "MIT"
        assert "Copyright (c) 2026 StarGazerQQD" in PROJECT_LICENSE_PATH.read_text(encoding="utf-8")
        assert project_license_sha256() == hashlib.sha256(PROJECT_LICENSE_PATH.read_bytes()).hexdigest()

    def test_project_license_uses_embedded_resource_when_frozen(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """冻结启动器必须从 PyInstaller 资源目录读取内嵌项目许可证。"""
        from blc_portable import project_license

        embedded_license = tmp_path / "LICENSE"
        embedded_content = project_license.PROJECT_LICENSE_PATH.read_bytes() + b"\nEmbedded frozen resource marker\n"
        embedded_license.write_bytes(embedded_content)
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

        frozen = runpy.run_path(project_license.__file__)
        assert frozen["PROJECT_LICENSE_PATH"] == embedded_license
        assert project_license.load_project_license() == embedded_content
        assert project_license.project_license_sha256() == hashlib.sha256(embedded_content).hexdigest()

    def test_project_license_rejects_wrong_holder(self, tmp_path: Path) -> None:
        """错误版权声明不得进入 Portable 发布制品。"""
        from blc_portable.project_license import load_project_license

        invalid = tmp_path / "LICENSE"
        invalid.write_text(
            'MIT License\nCopyright (c) 2026 Someone Else\nPermission is hereby granted\nTHE SOFTWARE IS PROVIDED "AS IS"',
            encoding="utf-8",
        )

        with pytest.raises(RuntimeError, match="Project license is invalid"):
            load_project_license(invalid)


class TestFullBuilder:
    def test_full_has_release_version(self) -> None:
        from blc_portable.builders.full import RELEASE_VERSION  # noqa: E402
        from version_loader import get_version

        assert RELEASE_VERSION == get_version()

    def test_full_check_missing_components(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Full build without portable-python or wheels must raise RuntimeError."""
        from blc_portable.builders import full  # noqa: E402

        monkeypatch.delenv("BLC_FIXTURE_BUILD", raising=False)
        monkeypatch.setattr(full, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(full, "LITE_DIR", tmp_path / "lite")
        monkeypatch.setattr(full, "DIST_DIR", tmp_path / "dist")
        full.LITE_DIR.mkdir()
        (full.LITE_DIR / f"BiliLiveCut-Portable-Lite-v{full.RELEASE_VERSION}-x64.exe").write_bytes(b"MZ-test")

        # Use an isolated source tree, even when the developer has built a real Full.
        with pytest.raises(RuntimeError, match="missing components") as error:
            full.build_full_bundle()
        for component in ("portable-python/python.exe", "vendor/wheels/", "bin/ffmpeg.exe", "bin/ffprobe.exe"):
            assert component in str(error.value)

    @pytest.fixture
    def bundle_inputs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        from blc_portable.builders import full

        monkeypatch.delenv("BLC_FIXTURE_BUILD", raising=False)
        monkeypatch.setattr(full, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(full, "PORTABLE_DIR", tmp_path)
        for attr in ("LITE_DIR", "DIST_DIR", "PAYLOAD_DIR", "RESOURCES_DIR"):
            monkeypatch.setattr(full, attr, tmp_path / attr)
        for directory in (
            full.LITE_DIR,
            full.PAYLOAD_DIR,
            tmp_path / "bin",
            tmp_path / "locks",
            tmp_path / "vendor/wheels",
        ):
            directory.mkdir(parents=True)
        for tool in ("ffmpeg.exe", "ffprobe.exe"):
            (tmp_path / "bin" / tool).write_bytes(b"MZ-test")
        (full.LITE_DIR / f"BiliLiveCut-Portable-Lite-v{full.RELEASE_VERSION}-x64.exe").write_bytes(b"MZ-lite")
        payload = dict(
            core_source_commit="a" * 40,
            core_source_commit_short="aaaaaaaa",
            builder_commit="b" * 40,
            payload_sha256="c" * 64,
        )
        (full.PAYLOAD_DIR / "payload_manifest.json").write_text(json.dumps(payload))

        locks = tmp_path / "locks"
        wheels = tmp_path / "vendor/wheels"
        shared = "shared-1-py3-none-any.whl"
        (wheels / shared).write_bytes(b"embedded")
        digest = hashlib.sha256(b"embedded").hexdigest()
        (locks / "bootstrap-wheels.json").write_text(json.dumps([{"wheel_filename": shared, "wheel_sha256": digest}]))
        hashes = {}
        for abi in ("311", "312"):
            lock = locks / f"requirements-runtime-py{abi}-win-x64.lock"
            wheel = f"demo-1-cp{abi}-none-win_amd64.whl"
            (wheels / wheel).write_bytes(abi.encode())
            lock.write_text(
                f"shared==1 --hash=sha256:{digest}  # {shared}\n"
                f"demo==1 --hash=sha256:{hashlib.sha256(abi.encode()).hexdigest()}  # {wheel}\n"
            )
            hashes[lock.name] = hashlib.sha256(lock.read_bytes()).hexdigest()
        lite = {
            "artifact_sha256": hashlib.sha256(b"MZ-lite").hexdigest(),
            "bootstrap_wheels": {shared: digest},
            "runtime_locks": hashes,
        }
        (full.LITE_DIR / "build-manifest.json").write_text(json.dumps(lite))
        python = tmp_path / "portable-python"
        python.mkdir()
        (python / "python.exe").write_bytes(b"MZ-python")
        return tmp_path

    def test_full_contains_both_abis_and_only_runtime_python(self, bundle_inputs: Path) -> None:
        from blc_portable.builders import full

        keep = {
            "LICENSE.txt",
            "Lib/venv/scripts/nt/python.exe",
            "Lib/ensurepip/_bundled/pip.whl",
            "Lib/site-packages/pip/main.py",
            "Lib/site-packages/pip-1.dist-info/METADATA",
            "Scripts/pip3.12.exe",
        }
        omit = {
            "Doc/index.html",
            "include/main.h",
            "libs/python.lib",
            "Lib/test/test_os.py",
            "Lib/turtledemo/example.py",
            "Lib/__pycache__/os.pyc",
            "Lib/a.pyc",
            "Lib/site-packages/pipx/main.py",
            "Scripts/pipx.exe",
            "python-3.12.10-amd64.exe",
        }
        for name in keep | omit:
            path = bundle_inputs / "portable-python" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"input")
        with zipfile.ZipFile(full.build_full_bundle()) as archive:
            files = {name.removeprefix(full.FULL_NAME + "/") for name in archive.namelist()}
            assert {
                name.removeprefix("portable-python/") for name in files if name.startswith("portable-python/")
            } == keep | {"python.exe"}
            assert {name for name in files if name.endswith(".whl") and name.startswith("vendor/")} == {
                "vendor/wheels/demo-1-cp311-none-win_amd64.whl",
                "vendor/wheels/demo-1-cp312-none-win_amd64.whl",
            }
            assert {"BiliLiveCut-Portable.exe", "LICENSE.txt", "bin/ffmpeg.exe", "bin/ffprobe.exe"} <= files
            assert full.FULL_NAME == f"BiliLiveCut-Portable-Full-{full.RELEASE_VERSION}-x64"
            readme = archive.read(f"{full.FULL_NAME}/README.txt").decode("utf-8")
            assert "storage/blc.db" in readme and "DATABASE_URL" in readme
            assert "Silero VAD included" in readme and "ASR weights are supplied separately" in readme
            assert "Fun-ASR-Nano-2512 is the default" in readme
            assert "Qwen3-ASR-0.6B and SenseVoice-Small are optional" in readme
            assert "--offline --engine-pack" in readme and "online download" in readme
            assert "Four ASR" not in readme and "data/" not in readme
            metadata = json.loads(archive.read(f"{full.FULL_NAME}/checksums.json"))
            assert metadata["exe_sha256"] == hashlib.sha256(b"MZ-lite").hexdigest()
        assert all((bundle_inputs / "portable-python" / name).is_file() for name in omit)

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ("missing", "Wheel set mismatch"),
            ("extra", "Wheel set mismatch"),
            ("tampered", "Wheel hash mismatch"),
            ("embedded", "Wheel hash mismatch"),
            ("launcher", "Lite EXE"),
            ("lock", "runtime lock mismatch"),
        ],
    )
    def test_full_rejects_inconsistent_inputs(self, bundle_inputs: Path, change: str, reason: str) -> None:
        from blc_portable.builders import full

        wheels = bundle_inputs / "vendor/wheels"
        if change == "missing":
            (wheels / "demo-1-cp311-none-win_amd64.whl").unlink()
        else:
            targets = {
                "extra": wheels / "stray.whl",
                "tampered": wheels / "demo-1-cp312-none-win_amd64.whl",
                "embedded": wheels / "shared-1-py3-none-any.whl",
                "launcher": next(full.LITE_DIR.glob("*.exe")),
                "lock": next((bundle_inputs / "locks").glob("*.lock")),
            }
            targets[change].write_bytes(b"changed")
        with pytest.raises(RuntimeError, match=reason):
            full.build_full_bundle()
        assert not list(full.DIST_DIR.glob("*.zip"))

    def test_full_archive_hashes_are_streamed(self, tmp_path: Path) -> None:
        """Full 制品必须同时生成可复核的 SHA-256 与 CRC32。"""
        from blc_portable.builders.full import _compute_archive_hashes

        artifact = tmp_path / "artifact.zip"
        artifact.write_bytes(b"BiliLiveCut Portable Full\n" * 10_000)

        sha256, crc32 = _compute_archive_hashes(artifact)

        import hashlib
        import zlib

        content = artifact.read_bytes()
        assert sha256 == hashlib.sha256(content).hexdigest()
        assert crc32 == f"{zlib.crc32(content) & 0xFFFFFFFF:08X}"

    def test_full_omits_fixture_engine_pack_crc32(self, tmp_path: Path) -> None:
        """Full 发布清单不能引用测试用 Engine Pack 的 CRC32。"""
        import json

        from blc_portable.builders.full import _load_production_engine_pack_crc32

        info_path = tmp_path / "engine-pack-info.json"
        info_path.write_text(
            json.dumps({"artifact_class": "fixture", "crc32": "1234ABCD"}),
            encoding="utf-8",
        )

        assert _load_production_engine_pack_crc32(info_path) == ""

    def test_full_loads_production_engine_pack_crc32(self, tmp_path: Path) -> None:
        """Full 发布清单应保留生产 Engine Pack 的规范化 CRC32。"""
        import json

        from blc_portable.builders.full import _load_production_engine_pack_crc32

        info_path = tmp_path / "engine-pack-info.json"
        info_path.write_text(
            json.dumps({"artifact_class": "production", "crc32": "ffd3a024"}),
            encoding="utf-8",
        )

        assert _load_production_engine_pack_crc32(info_path) == "FFD3A024"

    def test_full_rejects_production_engine_pack_without_crc32(self, tmp_path: Path) -> None:
        """生产 Engine Pack 元数据缺少 CRC32 时必须阻止构建。"""
        import json

        from blc_portable.builders.full import _load_production_engine_pack_crc32

        info_path = tmp_path / "engine-pack-info.json"
        info_path.write_text(json.dumps({"artifact_class": "production"}), encoding="utf-8")

        with pytest.raises(RuntimeError, match="missing crc32"):
            _load_production_engine_pack_crc32(info_path)
