"""验证 CHANGELOG 归档与索引完整性。"""

from __future__ import annotations

import re
from pathlib import Path

if __package__:
    from .archive_changelog import HEADING, ROOT, SERIES, current_label, read_archives, series_key
else:
    from archive_changelog import HEADING, ROOT, SERIES, current_label, read_archives, series_key


def main(root: Path = ROOT) -> int:
    """核对当前系列、历史归档、索引路径和实际版本标题。"""
    changelog = root / "CHANGELOG.md"
    directory = root / "docs" / "changelog"
    index = directory / "CHANGELOG_INDEX.md"
    try:
        main_headings = list(HEADING.finditer(changelog.read_text(encoding="utf-8")))
        archives = read_archives(directory)
        rows = index.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError) as error:
        print(error)
        return 1
    current_series = {match["series"] for match in main_headings}
    if len(current_series) != 1:
        print("主 CHANGELOG.md 必须包含且仅包含当前三级版本系列")
        return 1
    current = current_series.pop()
    current_versions = current_label([match["version"] for match in main_headings])
    if any(series_key(series) >= series_key(current) for series in archives):
        print(f"主 CHANGELOG.md 的 {current} 与历史系列重复或早于历史系列")
        return 1

    expected = {series: directory / f"CHANGELOG_PRE_{series}.md" for series in archives}
    expected[current] = changelog
    indexed: set[str] = set()
    for line in rows:
        if not re.match(r"^\| [0-9]", line):
            continue
        row = re.fullmatch(rf"\| ({SERIES}) \| \[`([^`]+)`\]\(\2\) \| (.+) \|", line)
        if not row:
            print(f"无法读取索引行：{line}")
            return 1
        series, target, versions = row.groups()
        path = directory / target
        if series in indexed or series not in expected or path.resolve() != expected[series].resolve():
            print(f"{series} 索引重复或目标不正确：{target}")
            return 1
        if not path.is_file() or versions != (current_versions if series == current else ", ".join(archives[series])):
            print(f"{series} 的索引与实际文件或版本标题不符")
            return 1
        indexed.add(series)
    missing = expected.keys() - indexed
    if missing:
        print(f"索引缺少系列：{', '.join(sorted(missing, key=series_key))}")
        return 1
    print(f"当前系列 {current}，已核对 {len(archives)} 个归档文件及索引")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
