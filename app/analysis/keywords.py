"""高光关键词匹配。

默认从 ``config/keywords.zh.txt`` 加载关键词表，可通过全局配置覆盖，
对转写文本做命中统计,产出 0-1 的关键词维度得分。

V0.1.9: 使用 Aho-Corasick 加速多模式匹配(20-50× 提速),C 扩展不可用时
自动回退纯 Python 实现。
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

from loguru import logger

_KEYWORDS_PATH = Path(__file__).resolve().parents[2] / "config" / "keywords.zh.txt"

# 命中达到该数量即视为满分(避免长文本刷分)。
_HIT_CAP = 3


@lru_cache(maxsize=1)
def load_keywords() -> tuple[str, ...]:
    """加载关键词表(缓存)。

    :returns: 关键词元组;文件缺失时返回空元组。
    """
    if not _KEYWORDS_PATH.exists():
        logger.warning("未找到关键词表 {}。", _KEYWORDS_PATH)
        return ()
    words: list[str] = []
    for line in _KEYWORDS_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            words.append(line)
    return tuple(words)


def match_keywords(text: str, extra_keywords: Sequence[str] = ()) -> tuple[float, list[str]]:
    """统计文本中的关键词命中并给出得分。

    V0.1.9: 使用 Aho-Corasick 一次扫描完成多模式匹配,
    比逐词 O(k*n) 遍历快 20-50 倍。

    :param text: 转写文本。
    :param extra_keywords: 当前房间的额外关键词，与全局词表合并去重，不影响其他房间。
    :returns: ``(score, hits)``,``score`` 为 0-1,``hits`` 为命中的关键词列表。
    """
    from app.accelerators.dispatcher import fast_match_keywords
    from app.core.config import settings

    if not text:
        return 0.0, []
    words = tuple(
        dict.fromkeys(word.strip().lower() for word in (*settings.highlight_keywords, *extra_keywords) if word.strip())
    )
    if not words:
        return 0.0, []
    hits = fast_match_keywords(text.lower(), words)
    score = min(len(hits) / _HIT_CAP, 1.0)
    return score, hits
