"""Changelog 归档脚本回归测试。"""

from __future__ import annotations

from pathlib import Path

from scripts.archive_changelog import _write_index
from scripts.archive_changelog import main as archive
from scripts.check_changelog_archive import main as check


def test_write_index_keeps_preexisting_archive_series(tmp_path: Path) -> None:
    """重建索引时不得丢失早于本轮归档的历史系列。"""
    (tmp_path / "CHANGELOG_PRE_0.1.11.md").write_text(
        "# CHANGELOG — 0.1.11 系列\n\n## V0.1.11 Alpha (2026-06-01)\n",
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG_PRE_0.1.13.md").write_text(
        "# CHANGELOG — 0.1.13 系列\n\n## V0.1.13.2 Alpha (2026-07-06)\n",
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG_PRE_0.1.17.md").write_text(
        "# CHANGELOG — 0.1.17 系列\n\n## V0.1.17.4 Alpha (2026-08-20)\n",
        encoding="utf-8",
    )

    _write_index(tmp_path, "0.1.18", ["V0.1.18"])

    index = (tmp_path / "CHANGELOG_INDEX.md").read_text(encoding="utf-8")
    assert "| 0.1.18 | [`../../CHANGELOG.md`](../../CHANGELOG.md) | 当前版本 |" in index
    assert "| 0.1.17 | [`CHANGELOG_PRE_0.1.17.md`](CHANGELOG_PRE_0.1.17.md) | V0.1.17.4 |" in index
    assert "| 0.1.13 | [`CHANGELOG_PRE_0.1.13.md`](CHANGELOG_PRE_0.1.13.md) | V0.1.13.2 |" in index
    assert "| 0.1.11 | [`CHANGELOG_PRE_0.1.11.md`](CHANGELOG_PRE_0.1.11.md) | V0.1.11 |" in index


def test_current_series_indexes_all_patch_versions_without_duplicate_archive(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    content = "# Changelog\n\n## V0.2.0.2 Alpha\n\n## V0.2.0.1 Alpha\n\n## V0.2.0 Alpha\n"
    changelog.write_text(content, encoding="utf-8")
    archive(tmp_path)
    directory = tmp_path / "docs" / "changelog"
    index = directory / "CHANGELOG_INDEX.md"
    original = index.read_text(encoding="utf-8")
    assert "当前版本系列（V0.2.0.2, V0.2.0.1, V0.2.0）" in original
    assert changelog.read_text(encoding="utf-8") == content
    assert not (directory / "CHANGELOG_PRE_0.2.0.md").exists()
    assert check(tmp_path) == 0
    index.write_text(original.replace("V0.2.0.1, ", ""), encoding="utf-8")
    assert check(tmp_path) == 1


def test_minor_release_archives_full_history_and_validates_links(tmp_path: Path) -> None:
    directory = tmp_path / "docs" / "changelog"
    directory.mkdir(parents=True)
    oldest = directory / "CHANGELOG_PRE_0.1.19.md"
    oldest.write_text("## V0.1.19 Alpha\n\n历史正文。\n", encoding="utf-8")
    history = (
        "## V0.1.20.6 Alpha\n\n完整历史正文。\n\n"
        "## V0.1.20.0 Alpha\n\n[旧版](docs/changelog/CHANGELOG_PRE_0.1.19.md#版本)\n"
    )
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## V0.2.0（候选版本）\n\n新版正文。\n\n" + history, encoding="utf-8")
    archive(tmp_path)
    previous = directory / "CHANGELOG_PRE_0.1.20.md"
    assert history.replace("(docs/changelog/", "(") in previous.read_text(encoding="utf-8")
    current = changelog.read_text(encoding="utf-8")
    assert "## V0.2.0（候选版本）\n\n新版正文。" in current
    assert "## V0.1.20" not in current
    assert check(tmp_path) == 0

    files = [changelog, oldest, previous, directory / "CHANGELOG_INDEX.md"]
    saved = [path.read_bytes() for path in files]
    archive(tmp_path)
    assert [path.read_bytes() for path in files] == saved
    index = directory / "CHANGELOG_INDEX.md"
    original = index.read_text(encoding="utf-8")
    assert "[`CHANGELOG_PRE_0.1.20.md`](CHANGELOG_PRE_0.1.20.md) | V0.1.20.6, V0.1.20.0" in original
    index.write_text(original.replace("(CHANGELOG_PRE_0.1.20.md)", "(CHANGELOG_PRE_0.1.19.md)"), encoding="utf-8")
    assert check(tmp_path) == 1
    index.write_text(original.replace("`CHANGELOG_PRE_0.1.20.md`", "`CHANGELOG_PRE_0.1.19.md`"), encoding="utf-8")
    assert check(tmp_path) == 1
    index.write_text(original.replace("CHANGELOG_PRE_0.1.20.md", "CHANGELOG_PRE_0.1.19.md"), encoding="utf-8")
    assert check(tmp_path) == 1
