from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def _write_web_plugin(root: Path) -> None:
    directory = root / "web-demo"
    directory.mkdir(parents=True)
    (directory / "plugin.json").write_text(
        json.dumps(
            {
                "id": "web-demo",
                "name": "Web 示例",
                "version": "2.0.0",
                "api_version": "1",
                "entrypoint": "main.py:Plugin",
                "description": "Web API 测试插件",
                "settings_page": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (directory / "main.py").write_text(
        """from app.plugins import BasePlugin, PluginSetting

class Plugin(BasePlugin):
    settings_schema = (
        PluginSetting(key="notice", label="通知文字", default="hello", required=True),
        PluginSetting(key="active", label="活动", kind="boolean", default=True),
    )
""",
        encoding="utf-8",
    )


def test_plugin_center_api_and_settings_page(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    from app.core.config import settings
    from app.web.main import app

    _write_web_plugin(tmp_path)
    monkeypatch.setattr(settings, "plugin_dir", str(tmp_path))

    with TestClient(app) as client:
        assert client.get("/").status_code == 404

        listing = client.get("/api/plugins")
        assert listing.status_code == 200
        listing_data = listing.json()
        assert listing_data["plugins"], listing_data
        plugin = listing_data["plugins"][0]
        assert plugin["id"] == "web-demo"
        assert plugin["settings_page"] is plugin["has_settings"] is True
        assert plugin["loaded"] is False

        settings_before_enable = client.get("/api/plugins/web-demo/settings")
        assert settings_before_enable.status_code == 409
        missing = client.get("/api/plugins/missing/settings")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "插件不存在"}

        enabled = client.patch("/api/plugins/web-demo", json={"enabled": True})
        assert enabled.status_code == 200
        assert enabled.json()["loaded"] is True
        assert enabled.json()["settings_page"] is True
        assert enabled.json()["settings_url"] == "/plugins/web-demo/settings"
        invalid = client.patch("/api/plugins/web-demo/settings", json={"values": {"private-key": "private-value"}})
        assert invalid.status_code == 422
        assert invalid.json() == {"detail": "插件配置无效，请检查清单和设置项"}

        assert client.get("/plugins/web-demo/settings").status_code == 404

        saved = client.patch(
            "/api/plugins/web-demo/settings",
            json={"values": {"notice": "已保存", "active": False}},
        )
        assert saved.status_code == 200
        fields = {field["key"]: field["value"] for field in saved.json()["fields"]}
        assert fields == {"notice": "已保存", "active": False}

        disabled = client.patch("/api/plugins/web-demo", json={"enabled": False})
        assert disabled.status_code == 200
        assert disabled.json()["loaded"] is False
        assert disabled.json()["enabled"] is False
        assert client.get("/api/plugins/web-demo/settings").status_code == 409


def test_plugin_management_keeps_settings_io_off_event_loop(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    import asyncio

    from sqlalchemy import event

    from app.core.config import settings
    from app.db.session import engine
    from app.web.main import app

    _write_web_plugin(tmp_path)
    monkeypatch.setattr(settings, "plugin_dir", str(tmp_path))
    observed: list[bool] = []

    def observe(parameters: object, **_kwargs: object) -> None:
        if "plugin.web-demo." not in str(parameters):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            observed.append(False)
        else:
            observed.append(True)

    path = "/api/plugins/web-demo"
    with TestClient(app) as client:
        event.listen(engine, "before_cursor_execute", observe, named=True)
        try:
            assert client.post("/api/plugins/refresh").status_code == 200
            assert client.patch(path, json={"enabled": True}).json()["loaded"]
            assert client.patch(path + "/settings", json={"values": {"notice": "已保存"}}).status_code == 200
            assert client.get(path + "/settings").json()["fields"][0]["value"] == "已保存"
            assert not client.patch(path, json={"enabled": False}).json()["loaded"]
        finally:
            event.remove(engine, "before_cursor_execute", observe)
    assert observed and not any(observed)


def test_plugin_scan_reports_only_public_manifest_diagnostics(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core.config import settings
    from app.web.main import app

    root = tmp_path / "plugins"
    _write_web_plugin(root)
    monkeypatch.setattr(settings, "plugin_dir", str(root))
    for directory, content in {
        "malformed": b'{"name":',
        "bad-encoding": b"\xff",
        "invalid": b'{"name":"private-input","private-key":"private-value"}',
    }.items():
        (root / directory).mkdir()
        (root / directory / "plugin.json").write_bytes(content)

    with TestClient(app) as client:
        for response in (client.get("/api/plugins"), client.post("/api/plugins/refresh")):
            assert response.status_code == 200
            payload = response.json()
            assert [plugin["id"] for plugin in payload["plugins"]] == ["web-demo"]
            errors = {item["directory"]: item["error"] for item in payload["scan_errors"]}
            assert set(errors) == {"malformed", "bad-encoding", "invalid"}
            assert "JSON" in errors["malformed"] and "UTF-8" in errors["bad-encoding"]
            assert "api_version" in errors["invalid"] and "entrypoint" in errors["invalid"]
            for detail in ("private-", "input_value", "ValidationError", "JSONDecodeError", "UnicodeDecodeError"):
                assert detail not in response.text


def test_polling_and_disabling_do_not_retry_failed_plugin(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core.config import settings
    from app.core.settings_store import set_bool
    from app.web.main import app

    root = tmp_path / "plugins"
    _write_web_plugin(root)
    monkeypatch.setattr(settings, "plugin_dir", str(root))
    attempts = root / "web-demo" / "attempts"
    (attempts.parent / "main.py").write_text(
        """from app.plugins import BasePlugin
class Plugin(BasePlugin):
    def on_enable(self, context):
        with (context.plugin_dir / 'attempts').open('a') as stream:
            stream.write('x')
        raise RuntimeError('unavailable')
""",
        encoding="utf-8",
    )
    set_bool("plugin.web-demo.enabled", True)
    with TestClient(app) as client:
        assert attempts.read_text() == "x"
        for _ in range(3):
            plugin = client.get("/api/plugins").json()["plugins"][0]
            assert plugin["enabled"] and not plugin["loaded"] and plugin["error"]
            assert client.get("/api/plugins/web-demo/settings").status_code == 409
        assert attempts.read_text() == "x"
        assert client.post("/api/plugins/refresh").status_code == 200
        assert attempts.read_text() == "xx"
        assert client.patch("/api/plugins/web-demo", json={"enabled": False}).status_code == 200
        assert attempts.read_text() == "xx"


def test_plugin_activation_keeps_exception_chain_out_of_api(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core.config import settings
    from app.web.main import app

    root = tmp_path / "plugins"
    _write_web_plugin(root)
    monkeypatch.setattr(settings, "plugin_dir", str(root))
    (root / "web-demo" / "main.py").write_text(
        """from app.plugins import BasePlugin
from app.plugins.manager import PluginStateError

class Plugin(BasePlugin):
    def on_enable(self, context):
        raise PluginStateError("private-plugin-detail") from OSError("private-cause")
""",
        encoding="utf-8",
    )
    with TestClient(app) as client:
        failed = client.patch("/api/plugins/web-demo", json={"enabled": True})
        assert failed.status_code == 409 and failed.json()["detail"]
        listings = (client.get("/api/plugins"), client.post("/api/plugins/refresh"))
        for response in (failed, *listings):
            for detail in ("private-", "PluginStateError", "OSError", "caused by"):
                assert detail not in response.text
        for response in listings:
            assert response.status_code == 200
            plugin = response.json()["plugins"][0]
            assert not plugin["enabled"] and not plugin["loaded"]
            assert "初始化失败" in plugin["error"]
