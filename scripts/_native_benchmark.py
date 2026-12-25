from __future__ import annotations

import argparse
import asyncio
import json
import math
import platform
import random
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier
from time import perf_counter_ns

import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.accelerators import dispatcher as native  # noqa: E402
from app.accelerators.python_fallback import speedups, speedups_round2  # noqa: E402

Case = tuple[Callable[[], object], object]


def _percentiles(samples: list[int]) -> dict[str, float]:
    ordered = sorted(samples)
    return {f"p{p}_ms": ordered[math.ceil(len(ordered) * p / 100) - 1] / 1e6 for p in (50, 95, 99)}


def _peak_rss() -> int:
    if sys.platform == "win32":
        return psutil.Process().memory_info().peak_wset
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def _case(name: str, room: int) -> Case:
    rng = random.Random(room)
    if name in ("live", "archive"):
        import zlib

        from app.sources.bilibili.danmaku import OP_MESSAGE, _decode_frame, encode_packet

        messages = [
            {
                "cmd": "DANMU_MSG",
                "info": [
                    [0, 1, 2, 16777215, 1700000000000 + i],
                    f"第{room}号房间测试弹幕 {i}",
                    [i, "用户", 0, 1],
                    [],
                    [],
                    [1, 0, 1],
                    {},
                ],
            }
            for i in range(256)
        ]
        raw = b"".join(encode_packet(OP_MESSAGE, json.dumps(m, ensure_ascii=False).encode()) for m in messages)
        frame = encode_packet(OP_MESSAGE, zlib.compress(raw), protover=2)
        return partial(_decode_frame, frame, filter_persistable=name == "live"), [(OP_MESSAGE, m) for m in messages]
    if name == "nano":
        from app.analysis.transcription.backends import _assign_nano_words
        from app.analysis.transcription.models import ASRSegmentResult, Word

        words_nano = [Word("字", i / 10, (i + 1) / 10) for i in range(1024)]

        def distribute() -> list[list[Word]]:
            parts = [ASRSegmentResult(i / 10, (i + 32) / 10, "字" * 32) for i in range(0, 1024, 32)]
            _assign_nano_words(parts, words_nano)
            return [p.words for p in parts]

        return distribute, [words_nano[i : i + 32] for i in range(0, 1024, 32)]
    if name == "speech":
        from app.analysis.hotspot_detector import _BucketBuilder, _fill_words

        words = [{"w": "词", "start": i / 16, "end": (i + 1) / 16} for i in range(8192)]

        def assign() -> list[list[dict[str, object]]]:
            builders = [_BucketBuilder() for _ in range(256)]
            _fill_words(builders, words, 512, 2)
            return [b.asr_tokens for b in builders]

        return assign, [words[i : i + 32] for i in range(0, len(words), 32)]
    if name == "midpoints":
        offsets = [rng.random() * 600 for _ in range(8192)]
        return partial(native.audio_bucket_indices, offsets, 600, 2, 300), speedups_round2.audio_bucket_indices(
            offsets, 600, 2, 300
        )
    if name == "whole":
        entries = tuple(("词", i / 10, i / 10 + (i % 7) / 10) for i in range(8192))
        index = native.create_word_index(entries)
        return partial(index.whole_words, 20, 320), [
            i for i, (_, a, b) in enumerate(entries) if 20 <= a < 320 and b <= 320
        ]
    if name == "comments":
        from app.recording.import_comments import _normalize_batch, _normalize_rows

        rows = [
            (f"0:00:{i % 60:02d}.125", "0:01:00.000", "甲 乙" if i % 23 else "甲 &amp; 乙", None) for i in range(1024)
        ]
        return partial(_normalize_batch, rows, 0, 60, 0), _normalize_rows(rows, 0, 60, 0)
    if name == "intervals":
        from app.analysis.editorial_contracts import TimeRange
        from app.analysis.editorial_evaluation import _reference_matches, match_intervals

        ranges = [TimeRange(start_s=i, end_s=i + rng.randrange(5, 60)) for i in range(256)]
        args = (ranges[::2], ranges[1::2], 0.5)
        return partial(match_intervals, *args), _reference_matches(*args)
    if name == "pcm":
        raw = rng.randbytes(262144)
        return partial(native.pcm16_statistics, raw), speedups_round2.pcm16_statistics(raw)
    words = tuple(f"{room:02x}{rng.getrandbits(40):010x}" for _ in range(1524))
    text = "测试".join(words[::97])
    return partial(native.fast_match_keywords, text, words), speedups.fast_match_keywords(text, words)


def _run(cases: list[Case], count: int, barrier: Barrier) -> tuple[list[int], int | None]:
    profile = native.require_native_backend()._profile_detach if native.get_backend() == "Rust" else None
    samples: list[int] = []
    barrier.wait(timeout=30)
    if profile:
        profile(True)
    try:
        for index in range(count):
            call, expected = cases[index % len(cases)]
            start = perf_counter_ns()
            actual = call()
            samples.append(perf_counter_ns() - start)
            if actual != expected:
                raise ValueError(f"房间索引 {index % len(cases)} 的输出与 Python 参考值不一致")
    finally:
        detached = profile(False) if profile else None
    return samples, detached


def _cache_counts() -> tuple[int, int]:
    counters = [native._keyword_automaton.cache_info(), native._large_keyword_automaton.cache_info()]
    return sum(x.hits for x in counters), sum(x.misses for x in counters)


async def measure(name: str, rooms: int, workers: int, count: int) -> dict[str, object]:
    """预热真实分派路径后测量调用分布、独立工作线程的让行时间与事件循环延迟。"""
    if not 1 <= workers <= rooms <= 16 or count < max(100, rooms):
        raise ValueError("需要 1 至 16 个房间，线程数不超过房间数，每线程至少 100 次调用")
    initial = psutil.Process().memory_info().rss
    cases = [_case(name, room) for room in range(rooms)]
    for call, expected in cases:
        if call() != expected:
            raise ValueError("预热输出与 Python 参考值不一致")
    hits, misses = _cache_counts()
    delays: list[int] = []
    barrier = Barrier(workers)
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        start = perf_counter_ns()
        pending = asyncio.gather(
            *(loop.run_in_executor(pool, _run, cases[i::workers], count, barrier) for i in range(workers))
        )
        while not pending.done():
            deadline = perf_counter_ns() + 1_000_000
            await asyncio.sleep(0.001)
            delays.append(max(0, perf_counter_ns() - deadline))
        results = await pending
        elapsed = perf_counter_ns() - start
    end_hits, end_misses = _cache_counts()
    samples = [value for batch, _ in results for value in batch]
    detached = sum(value for _, value in results if value is not None) if results[0][1] is not None else None
    return {
        "case": name,
        "rooms": rooms,
        "workers": workers,
        "calls": len(samples),
        "backend": native.get_backend(),
        "python": platform.python_version(),
        "cpu": platform.processor(),
        "rss_before_bytes": initial,
        "peak_rss_bytes": _peak_rss(),
        "elapsed_ms": elapsed / 1e6,
        "latency": _percentiles(samples),
        "detached_ns": detached,
        "detached_ratio": detached / sum(samples) if detached is not None else None,
        "heartbeat_samples": len(delays),
        "loop_delay": _percentiles(delays) if delays else None,
        "cache_hits": end_hits - hits,
        "cache_misses": end_misses - misses,
    }


def main() -> None:
    """每个进程仅运行一个工况，防止上一轮缓存和历史内存峰值影响本次测量。"""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument(
        "case",
        choices=("pcm", "keywords", "intervals", "comments", "whole", "midpoints", "speech", "nano", "live", "archive"),
    )
    parser.add_argument("--rooms", type=int, default=4)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--count", type=int, default=1000)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(measure(args.case, args.rooms, args.workers, args.count)), ensure_ascii=False))


if __name__ == "__main__":
    main()
