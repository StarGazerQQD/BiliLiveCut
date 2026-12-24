from __future__ import annotations

import argparse
from pathlib import Path
from zipfile import ZipFile


def check_wheel_assets(wheel: Path) -> None:
    """检查发布 wheel 中全部前端脚本的未压缩大小，包括延迟加载的分块。"""
    with ZipFile(wheel) as archive:
        scripts = [
            item
            for item in archive.infolist()
            if item.filename.startswith("app/web/ui/assets/") and item.filename.endswith(".js")
        ]
        if not scripts:
            raise ValueError(f"{wheel.name} 缺少前端 JavaScript 分块")
        for item in scripts:
            if item.file_size > 500_000:
                raise ValueError(f"{wheel.name} 中 {item.filename} 超过 500 kB（{item.file_size} 字节）")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("wheels", type=Path, nargs="+")
    for path in parser.parse_args().wheels:
        check_wheel_assets(path)
