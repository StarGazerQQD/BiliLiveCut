"""高光关键词匹配。

默认从 ``config/keywords.zh.txt`` 加载关键词表，可通过全局配置覆盖，
对转写文本做命中统计,产出 0-1 的关键词维度得分。

使用 Aho-Corasick 查找命中，按起点从左到右选取不重叠的关键词。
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

    同一起点优先选择最长词，独立出现的相同关键词可以重复计分。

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
    normalized = text.lower()
    matches = fast_match_keywords(normalized, words)
    if len(matches) < 2:
        return len(matches) / _HIT_CAP, matches

    # 两种后端都按命中终点返回词条。每个词从上次起点的下一字符继续定位，保留重叠候选。
    next_start: dict[str, int] = {}
    longest: dict[int, str] = {}
    for word in matches:
        start = normalized.index(word, next_start.get(word, 0))
        next_start[word] = start + 1
        if len(word) > len(longest.get(start, "")):
            longest[start] = word

    hits: list[str] = []
    end = 0
    for start in sorted(longest):
        if start >= end:
            word = longest[start]
            hits.append(word)
            end = start + len(word)
    score = min(len(hits) / _HIT_CAP, 1.0)
    return score, hits
