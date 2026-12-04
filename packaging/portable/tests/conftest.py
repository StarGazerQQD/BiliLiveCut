from __future__ import annotations

import pytest


@pytest.fixture
def release_fixture_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("BLC_RELEASE_SMOKE_FIXTURE_PACK", "1")
