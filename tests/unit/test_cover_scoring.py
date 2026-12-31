"""T2.3 灰度裸帧亮度/拉普拉斯清晰度面向过程内核与单遍封面提取回归测试。"""

from __future__ import annotations

import random
import shutil
import subprocess
from pathlib import Path

import pytest

from app.accelerators import dispatcher
from app.accelerators.python_fallback import speedups_round2 as reference
from app.clipping import cover as cover_mod
from app.core.config import settings

_HAS_FFMPEG = shutil.which(settings.ffmpeg_path) is not None and shutil.which(settings.ffprobe_path) is not None


@pytest.mark.parametrize("width,height", [(1, 1), (2, 2), (3, 1), (1, 4), (17, 13), (320, 180)])
def test_grayscale_frame_metrics_exact_parity_with_reference(width: int, height: int) -> None:
    rng = random.Random(202603 + width * 100 + height)
    pixels = bytes(rng.randrange(256) for _ in range(width * height))
    native_bright, native_var = dispatcher.grayscale_frame_metrics(pixels, width, height)
    ref_bright, ref_var = reference.grayscale_frame_metrics(pixels, width, height)
    assert native_bright == pytest.approx(ref_bright, rel=1e-12, abs=1e-12)
    assert native_var == pytest.approx(ref_var, rel=1e-11, abs=1e-9)


def test_sharp_checkerboard_scores_higher_laplacian_variance_than_flat_frame() -> None:
    w, h = 64, 64
    flat = bytes([128] * (w * h))
    checker = bytes(((x + y) % 2) * 200 + 28 for y in range(h) for x in range(w))
    flat_b, flat_v = dispatcher.grayscale_frame_metrics(flat, w, h)
    chk_b, chk_v = dispatcher.grayscale_frame_metrics(checker, w, h)
    assert flat_b == 128.0 and flat_v == 0.0
    assert chk_b == 128.0 and chk_v > 100_000.0

    batch = dispatcher.batch_grayscale_frame_metrics(flat + checker, w, h)
    assert len(batch) == 2
    assert batch[0] == (128.0, 0.0)
    assert batch[1][1] == pytest.approx(chk_v, rel=1e-12)


@pytest.mark.parametrize("width", [4097, 4098, 4099, 8196])
def test_extreme_laplacian_partial_and_full_blocks(width: int) -> None:
    row = (b"\x00\xff" * width)[:width]
    frame = (row + bytes(255 - x for x in row)) * 4
    expected = reference.grayscale_frame_metrics(frame, width, 8)
    assert expected == (127.5, 1020.0**2)
    assert dispatcher.batch_grayscale_frame_metrics(frame * 9, width, 8) == [expected] * 9


def test_grayscale_metrics_reject_invalid_dimensions_and_buffer_lengths() -> None:
    for fn in (dispatcher.grayscale_frame_metrics, reference.grayscale_frame_metrics):
        with pytest.raises(ValueError):
            fn(b"", 0, 10)
        with pytest.raises(ValueError):
            fn(b"123", 2, 2)
    for batch_fn in (dispatcher.batch_grayscale_frame_metrics, reference.batch_grayscale_frame_metrics):
        with pytest.raises(ValueError):
            batch_fn(b"12345", 2, 2)
        assert batch_fn(b"", 4, 4) == []


@pytest.mark.skipif(not _HAS_FFMPEG, reason="需要 FFmpeg")
def test_extract_cover_candidates_uses_batched_raw_pipe_and_exports_only_top_k(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = tmp_path / "sample.mp4"
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=15:duration=6",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    real_run = cover_mod.run_cancellable
    invocations: list[list[str]] = []

    def spy_run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
        if cmd[0] == settings.ffprobe_path:
            assert (kwargs["encoding"], kwargs["errors"]) == ("utf-8", "replace")
        invocations.append(list(cmd))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(cover_mod, "run_cancellable", spy_run)
    out_dir = tmp_path / "covers_out"
    results = cover_mod.extract_cover_candidates(video, count=3, out_dir=out_dir)

    assert len(results) == 3
    assert results == sorted(results, key=lambda r: -r["score"])
    jpg_files = list(out_dir.glob("*.jpg"))
    # 只对胜出的 Top 3 导出 JPEG，而非旧实现的 3*3 = 9 张临时 JPEG
    assert len(jpg_files) == 3
    # 1 次 ffprobe + 1 次批量 9 帧灰度裸流管道 + 3 次 Top JPEG 导出 = 5 次调用（旧实现为 1 + 9 = 10 次 + 27 次重读解码）
    assert len(invocations) == 5
    batch = next(command for command in invocations if "-filter_complex" in command)
    threads = int(batch[batch.index("-filter_complex_threads") + 1])
    inputs = batch[: batch.index("-filter_complex")]
    assert inputs.count("-i") == inputs.count("-threads") == 9
    assert [int(inputs[i + 1]) for i, arg in enumerate(inputs) if arg == "-threads"] == [max(1, threads // 9)] * 9

    from app.core.process_control import ProcessCancelledError

    target = tmp_path / "sample.jpg"
    assert cover_mod.export_clip_cover(video, target, 5, 6, 320, 180, None)
    previous = target.read_bytes()
    assert previous and list(tmp_path.glob("*.jpg")) == [target]
    with pytest.raises(ProcessCancelledError):
        cover_mod.export_clip_cover(video, target, 5, 6, 320, 180, lambda: True)
    assert target.read_bytes() == previous and list(tmp_path.glob("*.jpg")) == [target]
