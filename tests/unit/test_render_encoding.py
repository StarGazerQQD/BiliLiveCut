"""视频编码设置到实际 FFmpeg 命令的回归。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.clipping import core
from app.clipping.models import ClipOptions

if TYPE_CHECKING:
    from pytest import MonkeyPatch


@pytest.mark.parametrize(
    "options,encoder,quality_flag,quality",
    [
        (ClipOptions(crf=19, preset="slow"), "libx264", "-crf", "19"),
        (ClipOptions(video_encoder="nvidia", hardware_quality=17), "h264_nvenc", "-qp", "17"),
        (ClipOptions(video_encoder="intel", hardware_quality=18), "h264_qsv", "-global_quality", "18"),
        (ClipOptions(video_encoder="amd", hardware_quality=16), "h264_amf", "-qp_p", "16"),
    ],
)
def test_clip_command_uses_selected_encoder_and_backend_quality(
    tmp_path: Path, monkeypatch: MonkeyPatch, options: ClipOptions, encoder: str, quality_flag: str, quality: str
) -> None:
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(core, "run_cancellable", run)
    core._run_ffmpeg_clip(tmp_path / "list.txt", tmp_path / "clip.mp4", 2, 3, options, None)
    command = calls[0]
    assert len(calls) == 1
    assert command[command.index("-c:v") + 1] == encoder
    threads = [index for index, value in enumerate(command) if value == "-threads"]
    assert len(threads) == 2 and threads[0] < command.index("-i") < threads[1]
    assert command[threads[0] + 1] == command[threads[1] + 1]
    assert command[command.index(quality_flag) + 1] == quality
    assert "trim=start=2" in command[command.index("-vf") + 1]
    assert ("-crf" in command) == (encoder == "libx264")
    assert command[-1] == str(tmp_path / "clip.mp4")


@pytest.mark.parametrize(
    ("code", "stderr", "permanent"),
    [(139, b"", True), (-11, b"Connection timed out", True), (1, b"Connection timed out", False), (1, b"", True)],
)
def test_render_worker_preserves_encoder_exit_classification(
    tmp_path: Path, monkeypatch: MonkeyPatch, code: int, stderr: bytes, permanent: bool
) -> None:
    from app.core.ffmpeg_errors import FfmpegRenderError
    from app.pipeline.workers.render import _is_render_error_permanent

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, code, b"", stderr)

    monkeypatch.setattr(core, "run_cancellable", run)
    with pytest.raises(RuntimeError, match="encoder=nvidia") as caught:
        core._run_ffmpeg_clip(
            tmp_path / "list.txt", tmp_path / "clip.mp4", 0, 3, ClipOptions(video_encoder="nvidia"), None
        )
    assert isinstance(caught.value, FfmpegRenderError) and caught.value.return_code == code
    assert _is_render_error_permanent(caught.value) is permanent
    assert _is_render_error_permanent(RuntimeError(str(caught.value))) is permanent
    assert _is_render_error_permanent(RuntimeError("变体失败 [PROCESS_CRASH]: Connection timed out"))


def test_missing_hardware_encoder_fails_without_cpu_retry(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, b"", b"Unknown encoder 'h264_nvenc'")

    monkeypatch.setattr(core, "run_cancellable", run)
    with pytest.raises(RuntimeError, match="encoder=nvidia"):
        core._run_ffmpeg_clip(
            tmp_path / "list.txt", tmp_path / "clip.mp4", 0, 3, ClipOptions(video_encoder="nvidia"), None
        )
    assert len(calls) == 1
    assert "libx264" not in calls[0]


@pytest.mark.parametrize("preset,expected", [("speed", "p1"), ("balanced", "p4"), ("quality", "p7")])
def test_nvidia_uses_its_own_preset_values(preset: str, expected: str) -> None:
    # 配置入口的严格验证单独覆盖；此处通过模型构造获得准确的 Literal 类型。
    from app.core.config import Settings

    config = Settings(_env_file=None, clip_hardware_preset=preset)
    options = ClipOptions(video_encoder="nvidia", hardware_preset=config.clip_hardware_preset)
    command = options.video_encoding_args()
    assert command[command.index("-preset") + 1] == expected


@pytest.mark.parametrize(
    "encoder,expected_hwaccel",
    [
        ("cpu", None),
        ("nvidia", "cuda"),
        ("intel", "qsv"),
        ("amd", "d3d11va"),
    ],
)
def test_hardware_decode_flags_only_added_when_enabled_and_non_cpu(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    encoder: str,
    expected_hwaccel: str | None,
) -> None:
    monkeypatch.setattr("app.clipping.models.sys.platform", "win32")
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(core, "run_cancellable", run)
    opts = ClipOptions(video_encoder=encoder, hardware_decode=True)  # type: ignore[arg-type]
    core._run_ffmpeg_clip(tmp_path / "list.txt", tmp_path / "clip.mp4", 0, 3, opts, None)
    cmd = calls[0]
    if expected_hwaccel is None:
        assert "-hwaccel" not in cmd
    else:
        idx = cmd.index("-hwaccel")
        assert cmd[idx + 1] == expected_hwaccel
        assert idx < cmd.index("-f")


def test_render_variants_uses_single_pass_split_in_balanced_and_serializes_in_eco(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from app.core.configuration import ConfigurationChange, save_configuration
    from app.db.entities import ClipVariant, FinalClip, HighlightCandidate, HighlightEvent
    from app.db.session import get_session

    with get_session() as db:
        cand = HighlightCandidate(
            session_id=1,
            peak_ts=datetime.now(UTC),
            start_ts=datetime.now(UTC),
            end_ts=datetime.now(UTC),
            dedup_hash="single-pass-test",
        )
        db.add(cand)
        db.flush()
        assert cand.id is not None
        cid = cand.id
        db.add(HighlightEvent(candidate_id=cid, session_id=1))

    main_mp4 = tmp_path / "clip_1.mp4"
    main_mp4.write_bytes(b"main")
    srt = tmp_path / "sub.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n测试\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        for token in command:
            if token.endswith(".mp4") and token != str(main_mp4):
                Path(token).write_bytes(b"variant")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(core, "run_cancellable", fake_run)
    monkeypatch.setattr(core, "_media_has_audio_stream", lambda *_a, **_k: True)
    monkeypatch.setattr(core, "probe_media", lambda _p: (3.0, 1920, 1080))
    monkeypatch.setattr(core, "resolve_storage_path", lambda p: Path(p))
    monkeypatch.setattr(core, "to_storage_relative", lambda p: str(p))

    clip = FinalClip(candidate_id=cid, file_path=str(main_mp4))
    opts = ClipOptions(video_encoder="cpu", subtitle=False)

    # 1) balanced 档位：单遍 -filter_complex split/asplit 同时产出 3 个变体
    save_configuration(ConfigurationChange(values={"performance_profile": "balanced"}))
    balanced_variants: list[ClipVariant] = []
    core._render_variants(clip, opts, tmp_path / "concat.txt", 1.5, 3.0, srt, variants=balanced_variants)
    assert len(calls) == 1
    assert "-filter_complex" in calls[0]
    threads = core.current_budget().ffmpeg_threads
    assert int(calls[0][calls[0].index("-filter_complex_threads") + 1]) == threads
    outputs = calls[0][calls[0].index("-filter_complex") + 2 :]
    for _ in range(3):
        end = next(index for index, arg in enumerate(outputs) if arg.endswith(".mp4"))
        assert outputs[:end].count("-threads") == 1
        assert int(outputs[outputs.index("-threads") + 1]) == max(1, threads // 3)
        outputs = outputs[end + 1 :]
    fg = calls[0][calls[0].index("-filter_complex") + 1]
    assert "asplit=3" in fg
    assert "subtitles=filename=" in fg
    assert [v.variant_type for v in balanced_variants] == ["archive", "compressed", "subtitled"]

    # 2) eco 档位：自动切换为 3 次温和串行编码以避让前台任务
    calls.clear()
    save_configuration(ConfigurationChange(values={"performance_profile": "eco"}))
    eco_variants: list[ClipVariant] = []
    core._render_variants(clip, opts, tmp_path / "concat.txt", 1.5, 3.0, srt, variants=eco_variants)
    assert len(calls) == 3
    assert all("-filter_complex" not in cmd for cmd in calls)
    assert all(cmd[cmd.index("-i") + 2 :].count("-threads") == 1 for cmd in calls)
    assert [v.variant_type for v in eco_variants] == ["archive", "compressed", "subtitled"]


@pytest.mark.parametrize(
    ("encoder", "code", "diagnostic", "serial"),
    [
        ("nvidia", 1, b"OpenEncodeSessionEx failed: out of memory (10)", True),
        ("intel", 1, b"Maximum number of concurrent encoding sessions reached", True),
        ("nvidia", 139, b"OpenEncodeSessionEx failed: out of memory (10)", False),
        ("nvidia", 1, b"Unknown encoder 'h264_nvenc'", False),
        ("nvidia", 1, b"Out of memory", False),
        ("cpu", 1, b"OpenEncodeSessionEx failed: out of memory (10)", False),
    ],
)
def test_only_hardware_session_exhaustion_retries_variants_serially(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch, encoder: str, code: int, diagnostic: bytes, serial: bool
) -> None:
    from datetime import UTC, datetime

    from app.core.configuration import ConfigurationChange, save_configuration
    from app.db.entities import ClipVariant, FinalClip, HighlightCandidate, HighlightEvent
    from app.db.session import get_session

    save_configuration(
        ConfigurationChange(values={"performance_profile": "balanced", "performance_hw_encode_concurrency": 3})
    )
    with get_session() as db:
        now = datetime.now(UTC)
        db.add(HighlightCandidate(id=1, session_id=1, peak_ts=now, start_ts=now, end_ts=now, dedup_hash="serial"))
        db.flush()
        db.add(HighlightEvent(candidate_id=1, session_id=1))

    calls: list[list[str]] = []
    outputs: list[Path] = []

    def encode(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        if len(calls) == 1:
            outputs.extend(Path(arg) for arg in command if arg.endswith(".mp4"))
            assert len(outputs) == 3
            for file in outputs:
                file.write_bytes(b"partial")
            return subprocess.CompletedProcess(command, code, b"", diagnostic)
        if len(calls) == 2:
            assert all(not file.exists() for file in outputs)
        Path(command[-1]).write_bytes(b"encoded")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    def probe(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert "-show_entries" in command and Path(command[-1]).read_bytes() == b"encoded"
        return subprocess.CompletedProcess(command, 0, b'{"streams":[{"duration":3,"height":180,"width":320}]}', b"")

    monkeypatch.setattr(core, "run_cancellable", encode)
    monkeypatch.setattr(core.subprocess, "run", probe)
    variants: list[ClipVariant] = []
    clip = FinalClip(candidate_id=1, file_path=str(tmp_path / "sample.mp4"))
    subtitle = tmp_path / "sub.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\n测试\n", encoding="utf-8")

    def render() -> None:
        core._render_variants(
            clip, ClipOptions(video_encoder=encoder), tmp_path / "list.txt", 0, 3, subtitle, variants=variants
        )

    if serial:
        render()
        assert len(calls) == 4 and len(variants) == 3
        assert all(command.count("-c:v") == 1 and "libx264" not in command for command in calls[1:])
    else:
        with pytest.raises(RuntimeError, match="单遍派生变体渲染失败"):
            render()
        assert len(calls) == 1 and not variants
        assert all(not file.exists() for file in outputs)
