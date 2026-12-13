"""按三级版本系列归档 CHANGELOG。"""

from __future__ import annotations

import os
import re
from pathlib import Path

SERIES = r"[0-9]+\.[0-9]+\.[0-9]+"
HEADING = re.compile(rf"^## (?P<version>V?(?P<series>{SERIES})(?:\.[0-9]+)*[a-z]?)(?=\s|（|$)", re.MULTILINE)
ARCHIVE_NAME = re.compile(rf"CHANGELOG_PRE_(?P<series>{SERIES})\.md")
INDEX_NOTICE = "历史版本归档见 [docs/changelog/CHANGELOG_INDEX.md](docs/changelog/CHANGELOG_INDEX.md)。"
ROOT = Path(__file__).resolve().parents[1]


def series_key(series: str) -> tuple[int, ...]:
    """按三级版本的数值顺序比较系列。"""
    return tuple(int(part) for part in series.split("."))


def read_archives(directory: Path) -> dict[str, list[str]]:
    """读取各归档的实际版本，包括早期带字母后缀的发行版本。"""
    archives: dict[str, list[str]] = {}
    for path in directory.glob("CHANGELOG_PRE_*.md"):
        name = ARCHIVE_NAME.fullmatch(path.name)
        if name is None:
            raise ValueError(f"归档文件名无效：{path.name}")
        headings = list(HEADING.finditer(path.read_text(encoding="utf-8")))
        if not headings or max((m["series"] for m in headings), key=series_key) != name["series"]:
            raise ValueError(f"归档文件名与版本标题不符：{path.name}")
        archives[name["series"]] = [match["version"] for match in headings]
    return archives


def current_label(versions: list[str]) -> str:
    """同一系列有多个版本时，在索引保留各补丁版本的入口说明。"""
    return f"当前版本系列（{', '.join(versions)}）" if len(versions) > 1 else "当前版本"


def _write_index(directory: Path, current: str, current_versions: list[str]) -> None:
    rows = [
        "# CHANGELOG 归档索引",
        "",
        "| 三级版本系列 | 文件 | 含版本 |",
        "|-------------|------|--------|",
        f"| {current} | [`../../CHANGELOG.md`](../../CHANGELOG.md) | {current_label(current_versions)} |",
    ]
    archives = read_archives(directory)
    for series in sorted(archives, key=series_key, reverse=True):
        versions = archives[series]
        filename = f"CHANGELOG_PRE_{series}.md"
        rows.append(f"| {series} | [`{filename}`]({filename}) | {', '.join(versions)} |")
    (directory / "CHANGELOG_INDEX.md").write_text("\n".join(rows) + "\n", encoding="utf-8")


def _archive_links(body: str, root: Path, directory: Path) -> str:
    # 只移动指向仓库现存文件的相对链接，保留外部地址和页内锚点。
    def move_link(match: re.Match[str]) -> str:
        target = match["target"]
        if target.startswith(("/", "#")) or ":" in target:
            return match[0]
        path, mark, anchor = target.partition("#")
        if not (root / path).is_file():
            return match[0]
        relative = Path(os.path.relpath(root / path, directory)).as_posix()
        return f"]({relative}{mark}{anchor})"

    return re.sub(r"\]\((?P<target>[^\s()]+)\)", move_link, body)


def main(root: Path = ROOT) -> None:
    """保留最新系列，将历史发行说明完整移入归档并重建索引。"""
    changelog = root / "CHANGELOG.md"
    directory = root / "docs" / "changelog"
    directory.mkdir(parents=True, exist_ok=True)
    content = changelog.read_text(encoding="utf-8")
    headings = list(HEADING.finditer(content))
    if not headings:
        raise ValueError("主 CHANGELOG.md 未找到版本标题")
    current = max((heading["series"] for heading in headings), key=series_key)
    blocks: dict[str, list[str]] = {}
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
        body = content[heading.start() : end].rstrip()
        if body.endswith(INDEX_NOTICE):
            body = body.removesuffix(INDEX_NOTICE).rstrip().removesuffix("\n---").rstrip()
        blocks.setdefault(heading["series"], []).append(body)
    kept = blocks.pop(current)
    if blocks:
        archives = read_archives(directory)
        for series in blocks:
            if series in archives:
                raise ValueError(f"{series} 已有归档，请先核对重复来源")
        for series, entries in blocks.items():
            text = _archive_links("\n\n".join(entries), root, directory)
            header = f"# CHANGELOG — {series} 系列\n\n> 此文件已从主 CHANGELOG.md 归档。原始版本详见 Git 历史。"
            (directory / f"CHANGELOG_PRE_{series}.md").write_text(f"{header}\n\n{text}\n", encoding="utf-8")
        preface = content[: headings[0].start()].rstrip()
        if INDEX_NOTICE not in preface:
            preface = f"{preface}\n\n{INDEX_NOTICE}"
        changelog.write_text("\n\n".join([preface, *kept]) + "\n", encoding="utf-8")
    _write_index(directory, current, [h["version"] for h in headings if h["series"] == current])


if __name__ == "__main__":
    main()
